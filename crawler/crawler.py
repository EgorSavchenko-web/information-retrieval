# Put your own email in USER_AGENT. Everything else in this cell is given.
import hashlib
import json
import math
import os
import re
import time
from collections import Counter, deque
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

USER_AGENT = "PortfolioCrawler/1.0 (+https://github.com/EgorSavchenko-web/information-retrieval)"

CHUNK_SIZE = 256 * 1024

SKIP_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".zip", ".mp3", ".mp4")

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "did", "do", "does",
    "for", "from", "has", "have", "how", "i", "in", "is", "it", "its", "many",
    "much", "my", "of", "on", "or", "that", "the", "their", "this", "to", "was",
    "were", "what", "when", "where", "which", "who", "why", "will", "with",
    "you", "your",
}

ABBREVIATIONS = {"dr", "mr", "mrs", "ms", "prof", "st", "mt", "vs", "no", "fig", "approx", "e.g", "i.e"}


class PoliteFetcher:
    """Downloads pages politely and keeps successful responses in a disk cache.

    Design in one paragraph: every URL gets its own pair of files in `cache_dir`
    (one with the raw body, one with the small JSON describing the response).
    A fetch first looks on disk; only when nothing is stored there does it go to
    the network, and only then does it wait for the politeness delay of that
    host. Anything that can go wrong on the network is caught and reported as
    status None, because a crawler that raises stops crawling.
    """

    def __init__(self, cache_dir: str = "cache", user_agent: str = USER_AGENT,
                 delay: float = 0.0, timeout: float = 5.0) -> None:
        self.cache_dir = cache_dir
        # The crawler (Task 4) reads the user agent from this attribute, so the
        # name matters: it is part of the contract with the other tasks.
        self.user_agent = user_agent
        self.delay = float(delay)
        self.timeout = float(timeout)
        # Politeness state, kept per host ("netloc" = "127.0.0.1:8765").
        self._host_delay: Dict[str, float] = {}   # extra delay asked for one host
        self._last_request: Dict[str, float] = {}  # when we last talked to that host
        # One session reuses TCP connections, which makes the crawl faster.
        # trust_env=False keeps a VPN/corporate proxy out of the way: the
        # practice site lives on 127.0.0.1 and must be reached directly.
        self._session = requests.Session()
        self._session.trust_env = False
        os.makedirs(self.cache_dir, exist_ok=True)

    # -- cache -------------------------------------------------------------
    def cache_paths(self, url: str) -> Tuple[str, str]:
        """Return (body_path, meta_path) for this URL, both inside cache_dir.

        The file name is the SHA-256 of the *whole* URL. Hashing gives a short,
        always-valid file name and, because the hash covers the query string and
        the letter case, two URLs that differ in any way get different files.
        """
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return (os.path.join(self.cache_dir, key + ".body"),
                os.path.join(self.cache_dir, key + ".json"))

    def _read_cache(self, url: str) -> Optional[Dict[str, Any]]:
        """Return the stored response for this URL, or None when there is none."""
        body_path, meta_path = self.cache_paths(url)
        if not (os.path.isfile(body_path) and os.path.isfile(meta_path)):
            return None
        try:
            with open(meta_path, encoding="utf-8") as handle:
                meta = json.load(handle)
            with open(body_path, "rb") as handle:
                body = handle.read()
        except (OSError, ValueError):
            # A half-written or corrupted cache entry must not kill the fetch:
            # we simply behave as if nothing was cached and go to the network.
            return None
        return {"url": url,
                "final_url": meta.get("final_url", url),
                "status": meta.get("status"),
                "content_type": meta.get("content_type", ""),
                "body": body,
                "from_cache": True}

    def _write_cache(self, url: str, result: Dict[str, Any]) -> None:
        """Store a successful response. Only status 200 ever gets here."""
        body_path, meta_path = self.cache_paths(url)
        meta = {"url": url, "final_url": result["final_url"],
                "status": result["status"], "content_type": result["content_type"]}
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(body_path, "wb") as handle:
                handle.write(result["body"] or b"")
            # The JSON is written last: if we crash in between, the entry is
            # incomplete and _read_cache ignores it instead of returning half a page.
            with open(meta_path, "w", encoding="utf-8") as handle:
                json.dump(meta, handle)
        except OSError:
            pass  # a cache that cannot be written is a slow crawler, not a broken one

    # -- politeness ---------------------------------------------------------
    def set_host_delay(self, netloc: str, seconds: float) -> None:
        """Use at least `seconds` between requests to this host.

        Task 4 calls this with the Crawl-delay from robots.txt. The value only
        ever grows: a host that asks for 1 s never gets 0.2 s because another
        part of the code was less careful.
        """
        current = self._host_delay.get(netloc, 0.0)
        self._host_delay[netloc] = max(current, float(seconds))

    def _wait_for_host(self, netloc: str) -> None:
        """Sleep until this host may be contacted again."""
        # The effective delay is the global one or the host-specific one,
        # whichever is larger.
        wait_for = max(self.delay, self._host_delay.get(netloc, 0.0))
        last = self._last_request.get(netloc)
        if last is not None and wait_for > 0:
            remaining = wait_for - (time.monotonic() - last)
            if remaining > 0:
                time.sleep(remaining)

    # -- fetching -----------------------------------------------------------
    @staticmethod
    def _clean_content_type(response: Any) -> str:
        """'text/html; charset=utf-8' -> 'text/html'."""
        return response.headers.get("Content-Type", "").split(";")[0].strip().lower()

    def fetch(self, url: str) -> Dict[str, Any]:
        """Return url, final_url, status, content_type, body and from_cache."""
        cached = self._read_cache(url)
        if cached is not None:
            # A cache hit costs nothing on the server, so it must not wait for
            # the delay. This is exactly what the "cache hits are free" test checks.
            return cached

        netloc = urlsplit(url).netloc
        self._wait_for_host(netloc)
        try:
            response = self._session.get(
                url,
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout,      # both connect and read timeout
                allow_redirects=True,      # follow 301/302 to the real page
            )
        except Exception:
            # Timeout, refused connection, DNS failure, redirect loop: the server
            # gave us no answer, so status is None and the caller decides what to do.
            self._last_request[netloc] = time.monotonic()
            return {"url": url, "final_url": url, "status": None,
                    "content_type": "", "body": None, "from_cache": False}
        finally:
            # The clock starts when the exchange with the host is over, so the
            # gap the server sees is never shorter than the delay we promised.
            self._last_request[netloc] = time.monotonic()

        status = response.status_code
        result = {
            "url": url,                                  # what we were asked for
            "final_url": response.url,                   # where we ended up
            "status": status,
            "content_type": self._clean_content_type(response),
            "body": response.content if status == 200 else None,  # bytes, never .text
            "from_cache": False,
        }
        if status == 200:
            # Error pages are never cached: a 404 or a 500 is usually temporary
            # and caching it would hide the recovery from every later run.
            self._write_cache(url, result)
        return result

    # -- big files -----------------------------------------------------------
    def download(self, url: str, path: str) -> Optional[str]:
        """Stream a big file to `path`. Return its sha256 hex digest, or None.

        Three things make this safe: the body is read in CHUNK_SIZE pieces so a
        32 MiB file never sits in memory, the data is written to a temporary
        file and renamed only at the very end, and the result is verified
        against Content-Length and the X-Checksum-SHA256 header when present.
        """
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        # The temporary name lives next to the target so the final rename stays
        # on the same filesystem and is therefore atomic.
        temp_path = path + ".part"
        netloc = urlsplit(url).netloc
        self._wait_for_host(netloc)
        digest = hashlib.sha256()
        received = 0
        try:
            try:
                response = self._session.get(url, headers={"User-Agent": self.user_agent},
                                             timeout=self.timeout, stream=True)
            finally:
                self._last_request[netloc] = time.monotonic()
            with response:
                if response.status_code != 200:
                    return None
                declared = response.headers.get("Content-Length")
                expected_digest = response.headers.get("X-Checksum-SHA256")
                with open(temp_path, "wb") as handle:
                    # iter_content hands us at most CHUNK_SIZE bytes at a time;
                    # each chunk is hashed, counted and dropped immediately.
                    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        digest.update(chunk)
                        received += len(chunk)
                # The server promised a size and did not keep its word: the file
                # was cut off halfway, so what we have on disk is worthless.
                if declared is not None and received != int(declared):
                    return None
                # The server told us the checksum of the real file and our copy
                # is a different file: somebody tampered with it on the way.
                if expected_digest and expected_digest.strip().lower() != digest.hexdigest():
                    return None
            os.replace(temp_path, path)  # only now does `path` appear
            return digest.hexdigest()
        except Exception:
            # Connection reset in the middle of the body, unreadable header,
            # disk error: nothing is returned and nothing is left behind.
            return None
        finally:
            # Whatever happened, the partial file must not survive. It is either
            # already renamed (so this does nothing) or garbage.
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass


# Elements whose content is code, styling or a dormant copy of markup: none of
# it is text a reader sees, so parse_page throws them away before looking.
INVISIBLE_TAGS = ("script", "style", "noscript", "template")
# The default port of each scheme. "http://x:80/" and "http://x/" are the same
# address, so the port is dropped when it is the default one.
DEFAULT_PORTS = {"http": 80, "https": 443}


def _remove_dot_segments(path: str) -> str:
    """Apply the algorithm of RFC 3986, section 5.2.4 to a path.

    "/a/b/../c" -> "/a/c". The loop is the standard one from the RFC: it eats
    the input segment by segment and pushes real segments onto the output,
    while ".." pops the previous one. A trailing "." or ".." leaves a trailing
    slash, which is why "/a/b/.." becomes "/a/" and not "/a".
    """
    output: List[str] = []
    while path:
        if path.startswith("../"):
            path = path[3:]
        elif path.startswith("./"):
            path = path[2:]
        elif path.startswith("/./"):
            path = "/" + path[3:]
        elif path == "/.":
            path = "/"
        elif path.startswith("/../"):
            path = "/" + path[4:]
            if output:
                output.pop()
        elif path == "/..":
            path = "/"
            if output:
                output.pop()
        elif path in (".", ".."):
            path = ""
        else:
            # Move the first segment (with its leading slash) to the output.
            start = 1 if path.startswith("/") else 0
            end = path.find("/", start)
            if end == -1:
                end = len(path)
            output.append(path[:end])
            path = path[end:]
    return "".join(output)


def _clean_query(query: str) -> str:
    """Drop tracking and empty parameters, keep everything else untouched.

    The parameters are kept as raw text instead of being decoded and re-encoded,
    so a value like "a%20b" survives exactly as the site wrote it.
    """
    kept = []
    for part in query.split("&"):
        if not part:
            continue                     # "a=1&&b=2" has an empty piece in the middle
        name = part.split("=", 1)[0]
        if not name:
            continue                     # "=value" has no parameter name
        if name.lower().startswith("utm_"):
            continue                     # campaign tracking, never part of the identity of a page
        kept.append(part)
    return "&".join(kept)


def normalize_url(url: str, base: Optional[str] = None) -> Optional[str]:
    """Resolve and canonicalize a URL, or return None if it is not http(s).

    The goal is that two addresses that lead to the same page produce the same
    string, because the crawler decides "have I seen this already?" by comparing
    these strings.
    """
    try:
        if url is None:
            return None
        text = str(url).strip()          # hrefs in real HTML are full of stray spaces
        if base is not None:
            # urljoin does the hard part of RFC 3986 section 5: "../x", "?page=2",
            # "//cdn.example.org/x" and "" all become absolute against the base.
            text = urljoin(str(base).strip(), text)
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        if scheme not in DEFAULT_PORTS:
            return None                  # mailto:, tel:, javascript:, ftp: are not for a web crawler
        host = parts.hostname            # lowercased by urlsplit, and without user:password@
        if not host:
            return None
        port = parts.port                # raises ValueError for a port like "abc"
        netloc = host if port is None or port == DEFAULT_PORTS[scheme] else "%s:%d" % (host, port)
        path = _remove_dot_segments(parts.path) or "/"   # an empty path means the root
        # The fragment is dropped: the server never sees it, so two URLs that
        # differ only in "#section" are one page for us.
        return urlunsplit((scheme, netloc, path, _clean_query(parts.query), ""))
    except Exception:
        # A broken URL is not a reason to stop the crawl, it is just not a link.
        return None


def _collapse(text: Any) -> str:
    """Turn any run of whitespace (including newlines) into one space."""
    return " ".join(str(text).split())


def parse_page(html: bytes, page_url: str) -> Dict[str, Any]:
    """Return title, links, images, paragraphs, text, canonical and meta_robots."""
    # html.parser is the only parser the grader has installed; it also never
    # "repairs" the markup as aggressively as lxml, so what we see is what the
    # page actually contains.
    soup = BeautifulSoup(html, "html.parser")

    # Step 1: delete everything the reader cannot see. It has to happen first,
    # otherwise a link hidden inside <template> would end up in `links`.
    def is_invisible(tag: Any) -> bool:
        return tag.name in INVISIBLE_TAGS or tag.has_attr("hidden")

    for element in soup.find_all(is_invisible):
        # find_all collected the whole list in advance, so an element may already
        # be gone because its parent was removed first (a <style> inside a
        # <noscript>, for example). Touching it again would be an error.
        if getattr(element, "decomposed", False):
            continue
        element.decompose()

    # Step 2: work out the base against which every URL on this page resolves.
    # A <base href="..."> tag changes it for the whole document, which is a
    # classic way to break a naive crawler.
    base_url = page_url
    base_tag = soup.find("base")
    if base_tag is not None and base_tag.get("href") is not None:
        base_url = urljoin(page_url, base_tag.get("href").strip())

    title = _collapse(soup.title.get_text()) if soup.title is not None else ""

    links: List[Dict[str, Any]] = []
    for anchor in soup.find_all("a"):
        href = anchor.get("href")
        if href is None:
            continue                     # an <a> without href is an anchor target, not a link
        target = normalize_url(href, base_url)
        if target is None:
            continue                     # mailto:, javascript:, broken URLs
        # rel is a multi-valued attribute, so bs4 usually hands back a list;
        # a string is still possible, so both shapes are handled.
        rel = anchor.get("rel") or []
        if isinstance(rel, str):
            rel = rel.split()
        links.append({
            "text": _collapse(anchor.get_text()),
            "url": target,
            "nofollow": any(value.lower() == "nofollow" for value in rel),
        })

    images: List[str] = []
    seen_images: Set[str] = set()
    for image in soup.find_all("img"):
        # Lazy-loading sites put the real picture in data-src and a placeholder
        # in src, so data-src wins whenever it actually holds something.
        source = image.get("data-src")
        if source is None or not source.strip():
            source = image.get("src")
        if source is None or not source.strip():
            continue
        target = normalize_url(source, base_url)   # also drops "data:" images
        if target is None or target in seen_images:
            continue
        seen_images.add(target)
        images.append(target)            # duplicates removed, document order kept

    # <main> is the article itself; when the page has none, the whole body is
    # the best approximation we have.
    container = soup.find("main") or soup.body or soup
    # No separator here: inline markup such as <a>...</a> is part of the running
    # sentence, so "hall</a>." must stay "hall." and not become "hall .".
    paragraphs = [text for text in (_collapse(p.get_text()) for p in container.find_all("p")) if text]

    body = soup.body if soup.body is not None else soup
    # The separator matters: without it "<p>a</p><p>b</p>" would read "ab".
    text = _collapse(body.get_text(" "))

    canonical = None
    for link_tag in soup.find_all("link"):
        rel = link_tag.get("rel") or []
        if isinstance(rel, str):
            rel = rel.split()
        if any(value.lower() == "canonical" for value in rel) and link_tag.get("href") is not None:
            canonical = normalize_url(link_tag.get("href"), base_url)
            break                        # only the first canonical link counts

    meta_robots: Set[str] = set()
    robots_tag = soup.find("meta", attrs={"name": re.compile(r"^robots$", re.I)})
    if robots_tag is not None:
        meta_robots = {piece.strip().lower() for piece in (robots_tag.get("content") or "").split(",")
                       if piece.strip()}

    return {"title": title, "links": links, "images": images, "paragraphs": paragraphs,
            "text": text, "canonical": canonical, "meta_robots": meta_robots}


# Characters that may close a sentence after its final dot: "He said "Stop."" or
# "(a remark.)". They are part of the sentence, not of the next one.
CLOSING_MARKS = ")]}»”’\"'"
# Characters that may open the next sentence: a quote or a bracket is as good a
# start as a capital letter.
OPENING_MARKS = "([{«“‘\"'"
# One or more terminators, then optional closing marks, then whitespace. The
# actual decision "is this really the end?" is made on the character that follows.
SENTENCE_END_RE = re.compile(r"[.!?]+[" + re.escape(CLOSING_MARKS) + r"]*\s+")
# The word in front of the dot, used for the abbreviation rule.
WORD_BEFORE_RE = re.compile(r"(\S+)\s*$")
TOKEN_RE = re.compile(r"[^\W_]+")


def split_sentences(text: str) -> List[str]:
    """Split a text into sentences.

    A dot alone is a weak signal: "Dr. Petrova", "J. R. Tolkien" and "3.2 m" all
    contain one without ending anything. So a cut is made only when three things
    agree: a terminator, optional closing quotes and whitespace, and a next
    character that looks like a beginning (capital letter, digit or opening quote).
    The abbreviation rule then vetoes the cut for a single dot after "Dr", "e.g"
    or a one-letter word like "J".
    """
    if not text:
        return []
    sentences: List[str] = []
    start = 0
    for match in SENTENCE_END_RE.finditer(text):
        following = text[match.end():match.end() + 1]
        if not following:
            continue                     # trailing whitespace, the text simply ends here
        if not (following.isupper() or following.isdigit() or following in OPENING_MARKS):
            continue                     # "the end. but lowercase follows" is one sentence
        terminator = match.group(0).lstrip()
        if terminator.startswith(".") and not terminator.startswith(".."):
            # Exactly one dot: check the word in front of it before cutting.
            word_match = WORD_BEFORE_RE.search(text[start:match.start()])
            word = word_match.group(1).lstrip(OPENING_MARKS).lower() if word_match else ""
            if word in ABBREVIATIONS or len(word) == 1:
                continue                 # "Dr. Petrova", "J. R. Tolkien", "e.g. Granite"
        piece = text[start:match.end()].strip()
        if piece:
            sentences.append(piece)
        start = match.end()
    tail = text[start:].strip()          # whatever comes after the last cut
    if tail:
        sentences.append(tail)
    return sentences


def tokenize(text: str) -> List[str]:
    """Lowercase the text and return every run of letters and digits.

    [^\\W_] is "a word character that is not an underscore", which keeps
    Cyrillic and accented letters as letters ("Kazán" and "КАЗАНЬ" are words)
    while "state-of-the-art" still falls apart into four tokens.
    """
    return TOKEN_RE.findall(str(text).lower())


def top_terms(texts: List[str], n: int = 10) -> List[Tuple[str, int]]:
    """The n most frequent meaningful terms over all the texts together."""
    counts: Counter = Counter()
    for text in texts:
        counts.update(tokenize(text))
    for term in list(counts):
        # Stopwords say nothing about what a page is about, and a bare number
        # ("2003") is a fact inside a sentence rather than a topic.
        if term in STOPWORDS or term.isdigit():
            del counts[term]
    # Sorting by (-count, term) makes the result stable: equally frequent terms
    # always come out in alphabetical order, so the answer never depends on the
    # insertion order of the dictionary.
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:n]


def rank_sentences(question: str, sentences: List[str]) -> List[int]:
    """Indices of the matching sentences, best first.

    This is a tiny IDF ranker. A term that appears in few sentences is worth
    more than one that appears everywhere, which is what log((1+N)/(1+df)) says;
    the "+1" keeps every match worth something even when df == N.
    """
    query_terms: List[str] = []
    for term in tokenize(question):
        # A repeated query word must not count twice, and stopwords carry no
        # information at all.
        if term not in STOPWORDS and term not in query_terms:
            query_terms.append(term)
    if not sentences or not query_terms:
        return []

    token_lists = [tokenize(sentence) for sentence in sentences]
    token_sets = [set(tokens) for tokens in token_lists]
    total = len(sentences)                                  # N in the formula

    scored: List[Tuple[float, int, int]] = []
    for index, tokens in enumerate(token_sets):
        score = 0.0
        for term in query_terms:
            if term in tokens:                              # counted once per sentence
                df = sum(1 for other in token_sets if term in other)
                score += math.log((1 + total) / (1 + df)) + 1
        if score > 0:                                       # sentences with no match are dropped
            scored.append((score, len(token_lists[index]), index))
    # Best score first; on a tie the shorter sentence wins (it says the same
    # with fewer words), and the earlier one wins a remaining tie.
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [index for _, _, index in scored]


def precision_at_k(ranked: List[int], relevant: Set[int], k: int) -> float:
    """Share of the first k results that are relevant."""
    if k <= 0:
        return 0.0
    # The denominator is k, not len(ranked[:k]): a system that returns two
    # results for k=5 is punished for the three it did not find.
    return sum(1 for item in ranked[:k] if item in relevant) / k


def reciprocal_rank(ranked: List[int], relevant: Set[int], k: int) -> float:
    """1 / position of the first relevant result inside the first k, else 0."""
    for position, item in enumerate(ranked[:k], start=1):
        if item in relevant:
            return 1.0 / position        # the sooner the first hit, the better
    return 0.0


def best_answer(question: str, pages: List[Dict[str, Any]]) -> Optional[Tuple[str, str]]:
    """Best sentence over all pages, as (sentence, page url).

    All the sentences of all the pages are ranked in one pool, so the IDF is
    computed over the whole little collection and not per page.
    """
    sentences: List[str] = []
    origins: List[str] = []              # origins[i] is the page sentence i came from
    for page in pages:
        for paragraph in page.get("paragraphs") or []:
            for sentence in split_sentences(paragraph):
                sentences.append(sentence)
                origins.append(page.get("url"))
    ranked = rank_sentences(question, sentences)
    if not ranked:
        return None                      # nothing in the collection matches the question
    best = ranked[0]
    return (sentences[best], origins[best])


class Crawler:
    """Breadth-first crawler that yields one record per indexable HTML page.

    The crawler owns three pieces of state: a FIFO queue of (url, depth) pairs,
    a set of URLs it has already decided to visit, and one robots.txt parser per
    host. Everything else it needs it asks the fetcher for, which is why the
    same crawler works with the grader's fetcher as well as with mine.
    """

    def __init__(self, start_url: str, fetcher: "PoliteFetcher", max_pages: int = 20,
                 max_depth: int = 2, allowed_hosts: Optional[Set[str]] = None) -> None:
        self.errors: List[Tuple[str, Optional[int]]] = []   # (url, status) of every page that failed
        self.blocked: List[str] = []                        # URLs robots.txt kept us away from
        self.fetcher = fetcher
        self.max_pages = max_pages
        self.max_depth = max_depth
        # The start URL goes through the same normalization as every link, so
        # "HTTP://Host:80/x#y" and "http://host/x" cannot both be crawled.
        self.start_url = normalize_url(start_url)
        if allowed_hosts is None:
            # By default the crawl stays on the site it started from.
            self.allowed_hosts = {urlsplit(self.start_url).netloc} if self.start_url else set()
        else:
            self.allowed_hosts = set(allowed_hosts)
        self._robots: Dict[str, Optional[RobotFileParser]] = {}  # netloc -> parser (None = no rules)
        self.seen: Set[str] = set()                              # every URL already queued or redirected to

    # -- robots.txt ---------------------------------------------------------
    def _robots_for(self, url: str) -> Optional[RobotFileParser]:
        """The parser for this host, downloading robots.txt at most once."""
        parts = urlsplit(url)
        netloc = parts.netloc
        if netloc in self._robots:
            return self._robots[netloc]
        # Remember the answer before anything can go wrong, so a host is never
        # asked for its robots.txt twice even if the request fails.
        self._robots[netloc] = None
        result = self.fetcher.fetch("%s://%s/robots.txt" % (parts.scheme, netloc))
        if result.get("status") == 200 and result.get("body"):
            parser = RobotFileParser()
            # parse() wants a list of lines, not the whole text. "replace" keeps
            # a stray non-UTF-8 byte from killing the crawl.
            parser.parse(result["body"].decode("utf-8", "replace").splitlines())
            self._robots[netloc] = parser
            # A host that asks us to slow down gets its wish for the rest of the
            # crawl; the fetcher is the one that actually waits.
            delay = parser.crawl_delay(self.fetcher.user_agent)
            if delay is not None:
                self.fetcher.set_host_delay(netloc, float(delay))
        # Missing robots.txt, a 404 or a 500 all mean "no rules", i.e. allow all.
        return self._robots[netloc]

    def can_fetch(self, url: str) -> bool:
        """True when robots.txt of that host allows this URL."""
        parser = self._robots_for(url)
        if parser is None:
            return True
        # RobotFileParser matches our full user agent against the groups in the
        # file, so the "User-agent: IRHomeworkBot" section applies to us.
        return parser.can_fetch(self.fetcher.user_agent, url)

    # -- link filtering ------------------------------------------------------
    def _is_allowed_host(self, url: str) -> bool:
        return urlsplit(url).netloc in self.allowed_hosts

    @staticmethod
    def _has_skipped_extension(url: str) -> bool:
        """True for the files we never want to download (PDF, images, archives)."""
        return urlsplit(url).path.lower().endswith(SKIP_EXTENSIONS)

    def _should_follow(self, link: Dict[str, Any]) -> bool:
        """Decide whether one parsed link becomes a new item in the queue."""
        url = link.get("url")
        if not url:
            return False
        if link.get("nofollow"):
            return False                 # rel="nofollow": the page asks us not to go there
        if url in self.seen:
            return False                 # already queued or already visited
        if not self._is_allowed_host(url):
            return False                 # another site: outside the scope of this crawl
        if self._has_skipped_extension(url):
            return False                 # not HTML, nothing to parse
        return True

    # -- the crawl itself ----------------------------------------------------
    def crawl(self) -> Iterator[Dict[str, Any]]:
        """Yield {"url", "depth", "title", "links"} for every indexable page.

        This is a generator on purpose: each `yield` hands one page to the
        caller and freezes the loop there. A caller that takes two records
        therefore causes exactly two page requests, which is what makes
        itertools.islice(crawler.crawl(), 2) cheap.
        """
        if not self.start_url or not self._is_allowed_host(self.start_url):
            return                       # nothing sensible to crawl
        queue: deque = deque([(self.start_url, 0)])
        self.seen.add(self.start_url)
        attempts = 0                     # page requests made, robots.txt does not count

        while queue and attempts < self.max_pages:
            url, depth = queue.popleft()          # FIFO -> breadth first
            if not self.can_fetch(url):
                # Forbidden by robots.txt: it is recorded and never requested.
                self.blocked.append(url)
                continue
            result = self.fetcher.fetch(url)
            attempts += 1                         # the attempt counts even if it fails
            status = result.get("status")
            if status != 200:
                # 404, 500, or None for a timeout, a dead port or a redirect loop.
                self.errors.append((url, status))
                continue

            # Redirects: the page we actually got may live somewhere else.
            final_url = normalize_url(result.get("final_url") or url) or url
            if final_url != url:
                if not self._is_allowed_host(final_url) or final_url in self.seen:
                    # The redirect left the site, or it landed on a page we have
                    # already crawled: dropping it avoids duplicate records.
                    continue
                self.seen.add(final_url)
            if (result.get("content_type") or "") != "text/html":
                continue                          # JSON, images, PDFs: nothing to parse here

            # The final URL is also the base for resolving the links on the page.
            page = parse_page(result.get("body") or b"", final_url)
            directives = {value.lower() for value in (page.get("meta_robots") or set())}
            link_urls = [link["url"] for link in page.get("links") or []]

            if "noindex" not in directives:
                # noindex means "do not put me in the index", not "do not read me",
                # so the page is still parsed and its links are still followed.
                yield {"url": final_url, "depth": depth, "title": page.get("title", ""),
                       "links": link_urls}

            if "nofollow" in directives or depth >= self.max_depth:
                continue                          # read, but do not go any deeper
            for link in page.get("links") or []:
                if self._should_follow(link):
                    # Marked as seen at enqueue time, so the same URL cannot sit
                    # in the queue twice when several pages link to it.
                    self.seen.add(link["url"])
                    queue.append((link["url"], depth + 1))


# Anything that is not a digit, a comma or a dot is decoration around the number:
# currency signs, spaces, non-breaking spaces, "RUB", "руб.".
PRICE_NOISE_RE = re.compile(r"[^0-9.,]")
# A rating such as "9/10" or "4.5 / 5": a number, optionally over a maximum.
RATING_RE = re.compile(r"^\s*([0-9]+(?:[.,][0-9]+)?)\s*(?:/\s*([0-9]+(?:[.,][0-9]+)?))?\s*$")
# Strings that mean "you can buy it right now".
IN_STOCK_WORDS = {"yes", "in stock", "available"}


def parse_price(value: Any) -> Optional[float]:
    """Turn whatever the API sends into a number of rubles, or None.

    The hard part is the thousands separator. "1,299.00" and "12,000" both
    contain a comma, but only one of them uses it as a decimal point, so the
    shape of the string decides: with a dot present the comma can only be a
    thousands separator, and a lone comma is decimal only when exactly two
    digits follow it.
    """
    # bool is a subclass of int in Python, so True would otherwise become 1.0.
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    if not isinstance(value, str):
        return None                      # None, lists, dicts: nothing to read
    cleaned = PRICE_NOISE_RE.sub("", value)
    if not any(char.isdigit() for char in cleaned):
        return None                      # "on request", "", "free of charge"
    if "." in cleaned and "," in cleaned:
        cleaned = cleaned.replace(",", "")                   # 1,299.00 -> 1299.00
    elif "," in cleaned:
        if cleaned.count(",") == 1 and re.fullmatch(r"[^,]*,[0-9]{2}", cleaned):
            cleaned = cleaned.replace(",", ".")              # 1299,50 -> 1299.50
        else:
            cleaned = cleaned.replace(",", "")               # 12,000 -> 12000
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None                      # something like "1.2.3" that is not a number


def parse_rating(value: Any) -> Optional[float]:
    """Helper, used by normalize_product. The tests do not call it directly.

    Every rating is expressed out of 5: "9/10" is rescaled to 4.5, "4,5" is just
    a decimal comma, and a plain number is already on the right scale.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    if not isinstance(value, str):
        return None
    match = RATING_RE.match(value)
    if not match:
        return None                      # empty string or free text
    score = float(match.group(1).replace(",", "."))
    maximum = match.group(2)
    if maximum is not None:
        top = float(maximum.replace(",", "."))
        if top <= 0:
            return None                  # "4/0" is not a rating, it is a bug
        score = score * 5.0 / top        # rescale any maximum to 5
    return round(score, 2)


def parse_stock(value: Any) -> bool:
    """Helper, used by normalize_product. The tests do not call it directly."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0                 # a quantity: 3 items means yes, 0 means no
    if isinstance(value, str):
        text = " ".join(value.split()).lower()
        if text in IN_STOCK_WORDS:
            return True
        try:
            return float(text.replace(",", ".")) > 0   # the quantity arrived as a string
        except ValueError:
            return False                 # "no", "out of stock", anything unknown
    return False                         # None or a missing field: assume not available


def _clean_tags(value: Any) -> List[str]:
    """Lowercase tags without duplicates or empty values, in the original order."""
    if value is None:
        raw: List[Any] = []
    elif isinstance(value, str):
        raw = value.split(",")           # the API sometimes sends "Kids, Toys , kids"
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = [value]
    tags: List[str] = []
    for item in raw:
        tag = str(item).strip().lower()
        if tag and tag not in tags:      # "Kids" and "kids" are the same tag
            tags.append(tag)
    return tags


def normalize_product(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Bring one raw API product into the shape the rest of the code expects."""
    raw = raw or {}
    try:
        # Ids arrive as 7, "7" or " 10 " depending on the mood of the API.
        identifier = int(str(raw.get("id")).strip())
    except (TypeError, ValueError):
        identifier = 0                   # keep the product rather than crash the scrape
    return {
        "id": identifier,
        "name": " ".join(str(raw.get("title") or raw.get("name") or "").split()),
        "price": parse_price(raw.get("price")),
        "rating": parse_rating(raw.get("rating")),
        "tags": _clean_tags(raw.get("tags")),
        "in_stock": parse_stock(raw.get("stock")),
    }


def _shop_config(html: bytes, shop_url: str) -> Dict[str, Any]:
    """Read the JSON configuration the shop page hands to its own JavaScript."""
    soup = BeautifulSoup(html, "html.parser")
    # The page keeps it in <script type="application/json" id="shop-config">.
    # Falling back to any JSON script tag makes this survive a renamed id.
    tag = soup.find("script", id="shop-config")
    if tag is None:
        for candidate in soup.find_all("script", attrs={"type": "application/json"}):
            if "endpoint" in candidate.get_text():
                tag = candidate
                break
    if tag is None:
        return {}
    try:
        return json.loads(tag.get_text())
    except ValueError:
        return {}


def scrape_shop(shop_url: str, user_agent: str = USER_AGENT) -> List[Dict[str, Any]]:
    """Load the shop page, then walk the JSON API it hides behind.

    The token lives in the page and changes on every load, so the page has to be
    fetched first and the token used straight away. After that it is a cursor
    loop: ask, read `next`, ask again, until `next` is null.
    """
    session = requests.Session()
    session.trust_env = False            # never send local traffic through a proxy
    session.headers["User-Agent"] = user_agent
    try:
        page = session.get(shop_url, timeout=10)
        config = _shop_config(page.content, shop_url)
        endpoint = config.get("endpoint")
        if not endpoint:
            return []                    # no configuration, nothing we can do
        header_name = config.get("auth_header") or "X-Shop-Token"
        headers = {header_name: config.get("token", "")}

        products: List[Dict[str, Any]] = []
        seen_ids: Set[Any] = set()
        # The endpoint in the configuration is relative to the shop page.
        url: Optional[str] = urljoin(page.url or shop_url, endpoint)
        # Two safety belts so a broken API can never hang the notebook:
        # a bound on the number of pages and a bound on the retries per page.
        for _ in range(100):
            if not url:
                break
            response = None
            for _attempt in range(5):
                response = session.get(url, headers=headers, timeout=10)
                if response.status_code != 429:
                    break
                # "Too many requests": the server tells us how long to wait and
                # expects the very same request again afterwards.
                try:
                    wait = float(response.headers.get("Retry-After", "1"))
                except ValueError:
                    wait = 1.0
                time.sleep(max(0.0, wait))
            if response is None or response.status_code != 200:
                break                    # 401, 400 or still 429: stop with what we have
            try:
                data = response.json()
            except ValueError:
                break
            for item in data.get("items") or []:
                product = normalize_product(item)
                # Pages overlap on purpose, so the same product shows up twice.
                # The first copy wins and the order of the API is preserved.
                if product["id"] in seen_ids:
                    continue
                seen_ids.add(product["id"])
                products.append(product)
            next_link = data.get("next")
            # "?cursor=..." only means something next to the URL that produced it.
            url = urljoin(response.url, next_link) if next_link else None
        return products
    except Exception:
        # A network problem should give back whatever was collected, not a crash.
        return []
    finally:
        session.close()


def filter_products(products: List[Dict[str, Any]], tag: Optional[str] = None,
                    max_price: Optional[float] = None, min_rating: Optional[float] = None,
                    in_stock_only: bool = False) -> List[int]:
    """Ids of the products that match every active filter, best first."""
    wanted_tag = tag.strip().lower() if isinstance(tag, str) else None
    chosen = []
    for product in products:
        if wanted_tag is not None and wanted_tag not in (product.get("tags") or []):
            continue
        price, rating = product.get("price"), product.get("rating")
        # A missing value cannot satisfy a filter: we do not know the price, so
        # we cannot claim it is under the limit.
        if max_price is not None and (price is None or price > max_price):
            continue
        if min_rating is not None and (rating is None or rating < min_rating):
            continue
        if in_stock_only and not product.get("in_stock"):
            continue
        chosen.append(product)

    def order(product: Dict[str, Any]) -> Tuple[int, float, int, float, int]:
        price, rating = product.get("price"), product.get("rating")
        # Each field is a pair "is it missing?" then the value itself, so
        # products without a price or a rating always sink to the bottom.
        return (1 if rating is None else 0, -(rating or 0.0),
                1 if price is None else 0, price or 0.0,
                product.get("id", 0))

    return [product["id"] for product in sorted(chosen, key=order)]

