"""Nearest-neighbour indexes for the BookRec vector search API."""
from __future__ import annotations
from collections import Counter
import json
from pathlib import Path
import numpy as np


class BookIndex:
    _defaults = {
        "brute": {},
        "kdtree": {"leaf_size": 30},
        "balltree": {"leaf_size": 30},
        "annoy": {"n_trees": 20, "search_k": -1},
        "hnsw": {"M": 16, "ef_construction": 100, "ef_search": 100},
    }

    def __init__(self, method: str, params: dict | None = None, seed: int = 1729):
        if not isinstance(method, str) or method not in self._defaults:
            raise ValueError("unknown index method")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a dictionary")
        if isinstance(seed, (bool, np.bool_)) or not isinstance(seed, (int, np.integer)) or not 0 <= seed < 2**64:
            raise ValueError("seed must be an unsigned 64-bit integer")
        self.method, self.params, self.seed = method, dict(params or {}), int(seed)
        self._settings = self._defaults[method] | self.params
        for name in self._defaults[method]:
            value = self._settings[name]
            minimum = 2 if name == "M" else 1
            if (isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, np.integer))
                    or not (minimum <= value < 2**31 or (name == "search_k" and value == -1))):
                raise ValueError(f"invalid value for {name}")
            self._settings[name] = int(value)
            if name in self.params:
                self.params[name] = int(value)
        self._fitted = False

    @staticmethod
    def _check_vectors(vectors, dimension=None):
        try:
            x = np.asarray(vectors, dtype=np.float32)
        except (TypeError, ValueError) as exc:
            raise ValueError("vectors must be numeric") from exc
        if x.ndim != 2 or x.shape[1] == 0:
            raise ValueError("expected (count, positive_dimension) vectors")
        if dimension is not None and x.shape[1] != dimension:
            raise ValueError("query dimension does not match corpus")
        if not np.isfinite(x).all() or np.any(np.abs(np.linalg.norm(x, axis=1) - 1) > 1e-3):
            raise ValueError("vectors must be finite and unit-normalized")
        return np.array(x, dtype=np.float32, order="C", copy=True)

    def _set_corpus(self, vectors, book_ids, work_ids):
        self._fitted = False
        self._native = None
        self._annoy_file = None
        self.vectors = self._check_vectors(vectors)
        if not isinstance(book_ids, list) or not isinstance(work_ids, list):
            raise ValueError("IDs must be lists")
        if len(book_ids) != len(self.vectors) or len(work_ids) != len(self.vectors):
            raise ValueError("ID counts must match vectors")
        if any(not isinstance(s, str) or not s for s in book_ids + work_ids):
            raise ValueError("IDs must be nonempty strings")
        if len(set(book_ids)) != len(book_ids):
            raise ValueError("book IDs must be unique")
        self.book_ids, self.work_ids = list(book_ids), list(work_ids)
        self.dim = self.vectors.shape[1]
        self._work_counts = Counter(work_ids)

    def _build_tree(self):
        from sklearn.neighbors import BallTree, KDTree

        # Equalize the corpus norms so tree distance orders by the original
        # dot product even within the accepted input normalization tolerance.
        points = np.empty((len(self.vectors), self.dim + 1), dtype=np.float64)
        points[:, :-1] = self.vectors
        norm_sq = np.einsum("ij,ij->i", points[:, :-1], points[:, :-1])
        points[:, -1] = np.sqrt(norm_sq.max() - norm_sq)
        tree = KDTree if self.method == "kdtree" else BallTree
        return tree(points, leaf_size=self._settings["leaf_size"])

    def _make_ann_index(self):
        if self.method == "annoy":
            from annoy import AnnoyIndex

            return AnnoyIndex(self.dim, "dot")

        import hnswlib

        index = hnswlib.Index(space="ip", dim=self.dim)
        index.set_num_threads(1)
        return index

    def _build_native(self):
        if not len(self.vectors) or self.method == "brute":
            return
        if self.method in {"kdtree", "balltree"}:
            self._native = self._build_tree()
            return
        self._native = self._make_ann_index()
        if self.method == "annoy":
            self._native.set_seed(self.seed)
            for row, vector in enumerate(self.vectors):
                self._native.add_item(row, vector.tolist())
            self._native.build(self._settings["n_trees"], n_jobs=1)
        else:
            self._native.init_index(max_elements=len(self.vectors), M=self._settings["M"],
                                    ef_construction=self._settings["ef_construction"], random_seed=self.seed)
            self._native.add_items(self.vectors, num_threads=1)
            self._native.set_ef(self._settings["ef_search"])

    def fit(self, vectors, book_ids, work_ids):
        self._set_corpus(vectors, book_ids, work_ids)
        self._build_native()
        self._fitted = True

    def _annoy_rows(self, query, count, target, excluded):
        vector = query.tolist()
        effort = self._settings["search_k"]
        trees = self._settings["n_trees"]
        maximum = min(2**31 - 1, trees * len(self.vectors))
        while True:
            labels = self._native.get_nns_by_vector(vector, count, search_k=effort)
            eligible = [row for row in labels if self.work_ids[row] not in excluded]
            if len(eligible) >= target or effort >= maximum:
                return eligible
            visited = count * trees if effort == -1 else effort
            effort = min(maximum, max(count, 2 * visited))

    def _hnsw_rows(self, query, count, target, excluded):
        try:
            labels, _ = self._native.knn_query(query, k=count, num_threads=1)
            return [int(row) for row in labels[0] if self.work_ids[row] not in excluded]
        except RuntimeError as exc:
            if "Cannot return the results in a contiguous 2D array" not in str(exc):
                raise

        # A sparsely connected graph can yield fewer reachable labels than
        # knn_query requests. Try the required count using a native filter.
        def allowed(row):
            return self.work_ids[row] not in excluded

        count = target
        while count:
            try:
                labels, _ = self._native.knn_query(query, k=count, num_threads=1, filter=allowed)
                return labels[0].tolist()
            except RuntimeError as exc:
                if "Cannot return the results in a contiguous 2D array" not in str(exc):
                    raise
                count //= 2
        return []

    def _candidate_rows(self, query, target, blocked, excluded):
        total = len(self.vectors)
        if self.method == "brute" or target == total - blocked:
            # When every eligible book is requested, only ordering remains.
            return [row for row, work in enumerate(self.work_ids) if work not in excluded]

        count = target + blocked
        if self.method in {"kdtree", "balltree"}:
            point = np.zeros((1, self.dim + 1), dtype=np.float64)
            point[0, :-1] = query
            labels = self._native.query(point, k=count, return_distance=False)[0]
            return [int(row) for row in labels if self.work_ids[row] not in excluded]
        if self.method == "annoy":
            candidates = self._annoy_rows(query, count, target, excluded)
        else:
            candidates = self._hnsw_rows(query, count, target, excluded)

        # Keep the output length valid if native traversal cannot fill it.
        # Fill only missing slots in corpus order, without a distance scan.
        if len(candidates) < target:
            seen = set(candidates)
            for row, work in enumerate(self.work_ids):
                if row not in seen and work not in excluded:
                    candidates.append(row)
                    if len(candidates) == target:
                        break
        return candidates

    def search(self, query_vectors, k, exclude_work_ids):
        if not self._fitted:
            raise ValueError("fit or load the index first")
        q = self._check_vectors(query_vectors, self.dim)
        if isinstance(k, (bool, np.bool_)) or not isinstance(k, (int, np.integer)) or k < 0:
            raise ValueError("k must be a nonnegative integer")
        if not isinstance(exclude_work_ids, list) or len(exclude_work_ids) != len(q):
            raise ValueError("one exclusion list is required per query")
        for excluded in exclude_work_ids:
            if not isinstance(excluded, list) or any(not isinstance(w, str) for w in excluded):
                raise ValueError("exclusions must be lists of work-ID strings")
        output = []
        for query, excluded in zip(q, exclude_work_ids):
            excluded = set(excluded)
            blocked = sum(self._work_counts[work] for work in excluded)
            target = min(int(k), len(self.vectors) - blocked)
            if target == 0:
                output.append([])
                continue
            rows = self._candidate_rows(query, target, blocked, excluded)
            vectors = self.vectors if len(rows) == len(self.vectors) else self.vectors[rows]
            scores = np.einsum("ij,j->i", vectors, query, dtype=np.float64)
            ranked = sorted(zip(rows, scores), key=lambda pair: (-pair[1], self.book_ids[pair[0]]))
            output.append([{"book_id": self.book_ids[row], "score": float(score)}
                           for row, score in ranked[:target]])
        return output

    def save(self, directory):
        if not self._fitted:
            raise ValueError("cannot save an unfitted index")
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        if self._native is not None and self.method == "annoy":
            target = (path / "annoy.index").resolve()
            # Annoy maps the saved file. Saving over that same mapping is
            # unnecessary and may fail on Windows.
            if self._annoy_file != target or not target.is_file():
                self._native.save(str(target))
                self._annoy_file = target
        elif self._native is not None and self.method == "hnsw":
            self._native.save_index(str(path / "hnsw.index"))
        meta = {"schema_version": "1.0", "method": self.method, "params": self.params,
                "seed": self.seed, "book_ids": self.book_ids, "work_ids": self.work_ids}
        (path / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        np.savez(path / "vectors.npz", vectors=self.vectors)

    @classmethod
    def load(cls, directory):
        path = Path(directory)
        meta = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        if meta.get("schema_version") != "1.0":
            raise ValueError("unsupported saved-index version")
        obj = cls(meta["method"], meta["params"], meta["seed"])
        with np.load(path / "vectors.npz", allow_pickle=False) as saved:
            obj._set_corpus(saved["vectors"], meta["book_ids"], meta["work_ids"])
        if len(obj.vectors) and obj.method in {"annoy", "hnsw"}:
            obj._native = obj._make_ann_index()
            if obj.method == "annoy":
                obj._annoy_file = (path / "annoy.index").resolve()
                obj._native.load(str(obj._annoy_file))
            else:
                obj._native.load_index(str(path / "hnsw.index"))
                obj._native.set_ef(obj._settings["ef_search"])
        else:
            obj._build_native()
        obj._fitted = True
        return obj
