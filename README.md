# Information retrieval

Two projects from the Information Retrieval course at Innopolis University: a web crawler and a nearest-neighbour search index.

## Projects

| Directory | Work |
|---|---|
| [crawler/](crawler/) | Cached HTTP fetching, redirects, URL canonicalization, HTML parsing, sentence ranking, robots-aware breadth-first crawling, and paginated JSON API scraping. |
| [vector-search/](vector-search/) | Exact and approximate inner-product search over normalized book embeddings, with work-level exclusions and index persistence. |

## Run

Python 3.10 or newer.

```bash
python -m pip install -r requirements.txt
jupyter lab crawler/crawler.ipynb
```

The crawler notebook runs against the included local practice server. It does not need to crawl an external website. The implementation is also available as [crawler.py](crawler/crawler.py).

The practice server and assignment scaffold are course-provided material. The completed crawler, parsing, ranking, scraping, and index implementations are the coursework solutions.

## Vector search

For the optional Annoy and HNSW backends, install requirements-ann.txt. Their Python packages contain native code and may need a C++ build toolchain on systems without suitable wheels. Brute force, KDTree, and BallTree use the main requirements.


[solution.py](vector-search/solution.py) exposes `BookIndex` with `fit`, `search`, `save`, and `load`. Supported backends are brute force, KDTree, BallTree, Annoy, and HNSW. Scores use inner products; vectors must have unit norm. Ties are ordered by book ID.

```python
import sys
import numpy as np
sys.path.insert(0, "vector-search")
from solution import BookIndex

vectors = np.eye(3, dtype=np.float32)
index = BookIndex("brute")
index.fit(vectors, ["book-a", "book-b", "book-c"], ["work-a", "work-b", "work-c"])
print(index.search(vectors[:1], k=2, exclude_work_ids=[[]]))
```

[The report](vector-search/report.pdf), [configuration](vector-search/config.json), and [benchmark evidence](vector-search/evidence/) document the submitted experiments. The original BookRec corpus and external grading harness are not bundled; the index API can be used with independently supplied vectors.
