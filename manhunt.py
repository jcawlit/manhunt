#!/usr/bin/env python3
"""manhunt — search local C library and system call documentation."""
import argparse
import bz2
import gzip
import json
import lzma
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

SECTIONS = ("2", "3")
TYPE_SECTIONS = ("2type", "3type")
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "manhunt"
if not os.environ.get("XDG_CACHE_HOME") and CACHE.parent.is_dir() and not os.access(CACHE.parent, os.W_OK):
    CACHE = Path(__file__).resolve().parent / ".cache" / "manhunt"
VERSION = 2
FNAME_RE = re.compile(r"^(.+)\.(\d[a-z]*)(?:\.(gz|bz2|xz|lzma|zst))?$")
REF_RE = re.compile(r"\b([A-Za-z_][\w.-]*)\((\d[a-z]*)\)")
STOP = set("""a an and are as at be by can do does for from how i if in into is it its
my of on or the this to use using want way what when which with""".split())

# Plain-English word -> words the man pages tend to use instead.
SYNONYMS = {
    "pid": "process identification", "id": "identification", "permissions": "mode access",
    "delete": "remove unlink erase", "remove": "unlink delete", "erase": "remove unlink",
    "rename": "move", "move": "rename", "folder": "directory dir", "directory": "dir",
    "dir": "directory", "timestamp": "time mtime atime ctime", "modification": "mtime modify",
    "modified": "mtime", "date": "time calendar", "clock": "time",
    "sleep": "nanosleep suspend delay", "delay": "sleep", "pause": "sleep suspend delay",
    "second": "time sleep", "size": "length", "permission": "mode chmod access",
    "owner": "chown uid", "metadata": "stat status", "info": "status information",
    "exist": "access stat", "number": "integer numeric", "integer": "long int number",
    "int": "integer", "float": "double floating", "double": "floating",
    "convert": "conversion", "parse": "convert scan", "string": "str",
    "compare": "comparison cmp", "copy": "duplicate cpy", "duplicate": "copy dup",
    "concatenate": "append cat", "append": "concatenate", "join": "concatenate",
    "search": "find locate", "find": "search locate", "split": "token tokenize separate",
    "lowercase": "lower case", "uppercase": "upper case", "random": "rand pseudo",
    "sort": "qsort order", "memory": "mem allocate allocation", "allocate": "alloc malloc memory",
    "free": "deallocate release", "resize": "realloc reallocate", "child": "fork process",
    "process": "pid", "spawn": "fork exec create process", "run": "execute exec",
    "execute": "exec", "kill": "signal terminate", "terminate": "exit kill",
    "thread": "pthread", "lock": "mutex", "mutex": "lock", "wait": "suspend",
    "env": "environment", "environment": "env", "variable": "var", "error": "errno",
    "network": "socket", "connect": "connection socket", "server": "listen accept bind socket",
    "client": "connect socket", "dns": "hostname address resolve getaddrinfo",
    "ip": "address internet inet", "address": "addr", "pipe": "fifo",
    "terminal": "tty termios", "keyboard": "terminal input", "print": "output write printf format",
    "output": "write", "input": "read", "write": "output", "read": "input",
    "file": "descriptor fd stream", "line": "newline", "user": "uid passwd",
    "home": "passwd", "cwd": "working directory", "current": "working", "map": "mmap mapping",
    "timer": "alarm interval", "regex": "regular expression regcomp",
    "glob": "pattern wildcard", "wildcard": "glob pattern", "event": "poll select epoll",
    "poll": "multiplex select epoll", "shared": "shm", "dynamic": "dlopen library",
    "make": "create", "new": "create", "create": "make", "list": "entries readdir scandir",
    "lookup": "resolve translation", "check": "test status", "seek": "offset position lseek",
    "position": "offset", "send": "write transmit", "receive": "read recv",
    "trim": "strip whitespace", "length": "size strlen", "character": "char",
    "byte": "char octet", "fill": "set memset", "zero": "clear memset",
}


# ------------------------------------------------------------------ text ----
def stem(t):
    if t.endswith("s") and t[:-1] in SYNONYMS:
        t = t[:-1]
    for suf in ("ations", "ation", "ings", "ing", "ions", "ion", "ies", "ied", "ers", "er",
                "ed", "es", "ly", "s"):
        if t.endswith(suf) and len(t) - len(suf) >= 3:
            return t[: -len(suf)] + ("y" if suf in ("ies", "ied") else "")
    return t


def tokens(s):
    s = s.replace("_", " ")  # st_mtime -> st mtime
    return [stem(t) for t in re.findall(r"[a-z][a-z0-9]*", s.lower()) if t not in STOP]


# -------------------------------------------------------------- indexing ----
def man_dirs():
    mp = os.environ.get("MANPATH", "").strip(":")
    for cmd in (["manpath", "-q"], ["man", "--path"]):
        if mp:
            break
        try:
            mp = subprocess.run(cmd, capture_output=True, text=True).stdout.strip()
        except FileNotFoundError:
            pass
    return [d for d in (mp or "/usr/share/man:/usr/local/share/man").split(":") if os.path.isdir(d)]


def head_of(path):
    op = {".gz": gzip.open, ".bz2": bz2.open, ".xz": lzma.open, ".lzma": lzma.open}.get(
        os.path.splitext(path)[1], open)
    try:
        with op(path, "rb") as f:
            return f.read(200).decode("latin-1")
    except Exception:
        return ""


def find_pages():
    """Prefer the first copy of a page on MANPATH. Defer reading until a file changes."""
    pages = {}
    for root in dict.fromkeys(os.path.realpath(d) for d in man_dirs()):
        for sec in SECTIONS + TYPE_SECTIONS:
            directory = os.path.join(root, "man" + sec)
            if not os.path.isdir(directory):
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    match = FNAME_RE.match(entry.name)
                    if not match or match[2] not in SECTIONS + TYPE_SECTIONS:
                        continue
                    key = (match[1], match[2])
                    if key in pages or not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat()
                    pages[key] = (entry.path, st.st_mtime_ns, st.st_size)
    return [pages[key] for key in sorted(pages)]


def render(path, width=120):
    env = dict(os.environ, MANWIDTH=str(width), MAN_KEEP_FORMATTING="", MANPAGER="cat",
               PAGER="cat", LC_ALL="C.UTF-8")
    try:
        out = subprocess.run(["man", "-l", path], capture_output=True, env=env,
                             timeout=30, check=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    out = re.sub(r".\x08", "", out)
    return re.sub(r"\x1b\[[0-9;]*m", "", out).expandtabs()


def sections_of(text):
    # Keep the original line breaks for C declarations. Join hyphenated prose.
    parts = re.split(r"^([A-Z][A-Z0-9 ,/_-]+) *$", text, flags=re.M)
    return {title: textwrap.dedent(re.sub(r"‐\n +", "", body)).strip()
            for title, body in zip(parts[1::2], parts[2::2])}


def compact(text):
    return " ".join(text.split())


def parse(path):
    name, sec, _ = FNAME_RE.match(os.path.basename(path)).groups()
    if head_of(path).lstrip().startswith(".so "):
        return None
    text = render(path)
    if not text.strip():
        raise ValueError(path)
    s = sections_of(text)
    line = compact(s.get("NAME", name))
    names, sep, desc = line.partition(" - ")
    if not sep:
        names, desc = name, line
    names = names.strip(" ,")
    synopsis = s.get("SYNOPSIS", "")
    body = compact(s.get("DESCRIPTION", ""))
    sample = synopsis + "\n" + body[:10000]
    refs = [f"{n}({sc})" for n, sc in REF_RE.findall(s.get("SEE ALSO", ""))
            if (n, sc) != (name, sec)]
    errors = s.get("ERRORS", "")
    if name == "errno":
        errors = s.get("DESCRIPTION", "")
    codes = re.findall(r"^\s*(E[A-Z0-9]{2,})\b", errors, re.M)
    return {
        "page": name, "sec": sec, "path": path, "names": names, "desc": desc,
        "headers": sorted(set(re.findall(r"#\s*include\s*<([^>]+)>", synopsis))),
        "head": Counter(tokens(f"{names} {desc}")),
        "body": Counter(tokens(sample)),
        "symbols": sorted(set(re.findall(r"\b\w+_\w+\b", sample))),
        "refs": list(dict.fromkeys(refs)), "errors": sorted(set(codes)),
        "synopsis": synopsis, "library": compact(s.get("LIBRARY", "")),
        "returns": compact(s.get("RETURN VALUE", ""))[:1200],
        "blurb": f"{names}: {desc}. {body[:500]}",
    }


def combine(records):
    # Never modify the cached function page. Its matching type can change independently.
    types = {d["page"]: d for d in records if d and d["sec"] in TYPE_SECTIONS}
    docs = []
    for d in records:
        if not d or d["sec"] not in SECTIONS:
            continue
        t = types.get(d["page"])
        if t:
            d = dict(d, body=Counter(d["body"]) + Counter(t["body"]) + Counter(t["head"]),
                     symbols=sorted(set(d["symbols"] + t["symbols"])),
                     headers=sorted(set(d["headers"] + t["headers"])),
                     blurb=d["blurb"] + " " + t["blurb"][:300])
        docs.append(d)
    return docs + [d for d in records if d and d["sec"] in TYPE_SECTIONS]


def load_index(verbose=False):
    if not shutil.which("man"):
        sys.exit("manhunt needs the man command.")
    path = CACHE / "index.json"
    try:
        data = json.loads(path.read_text())
        old = data["files"] if data["version"] == VERSION else {}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}
    pages = find_pages()
    if not pages:
        sys.exit("No section 2 or 3 pages found. Check MANPATH or install manpages-dev.")
    files = {}
    changed = []
    for filename, mtime, size in pages:
        if old.get(filename, [])[:2] == [mtime, size]:
            files[filename] = old[filename]
        else:
            changed.append(filename)
            files[filename] = [mtime, size]
    if changed:
        print(f"Indexing {len(changed)} new or changed files…", file=sys.stderr, flush=True)
        def read(filename):
            try:
                files[filename].append(parse(filename))
            except ValueError:
                print(f"Cannot render {filename}", file=sys.stderr)
        with ThreadPoolExecutor(max_workers=min(8, (os.cpu_count() or 2) * 2)) as pool:
            list(pool.map(read, changed))
        files = {k: v for k, v in files.items() if len(v) == 3}
    docs = combine([v[2] for v in files.values()])
    if not docs:
        sys.exit("No readable C man pages found.")
    if changed or files.keys() != old.keys():
        CACHE.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=CACHE, delete=False) as tmp:
            json.dump({"version": VERSION, "files": files}, tmp, separators=(",", ":"))
        os.replace(tmp.name, path)
    if verbose:
        print(f"{len(docs)} pages, {len(changed)} files processed. Cache {path}", file=sys.stderr)
    return docs


# ---------------------------------------------------------------- search ----
def page_id(doc):
    return f"{doc['page']}({doc['sec']})"


def aliases(doc):
    return {doc["page"].lower(), *(n.strip().lower() for n in doc["names"].split(","))}


def lookup(query):
    """Accept foo, foo(), foo(3) and the traditional man 3 foo ordering."""
    q = query.strip()
    match = re.fullmatch(r"([\w.-]+)\(([23](?:type)?)?\)", q)
    if match:
        return match[1], match[2] or ""
    match = re.fullmatch(r"([23](?:type)?)\s+(.+)", q)
    return (match[2], match[1]) if match else (q, "")


def concepts(query):
    # A synonym and the original word are alternatives, not two independent votes.
    for word in dict.fromkeys(re.findall(r"[a-z][a-z0-9]*", query.lower())):
        if word in STOP:
            continue
        root = stem(word)
        synonyms = SYNONYMS.get(word, SYNONYMS.get(word.rstrip("s"), SYNONYMS.get(root, "")))
        yield root, {stem(s) for s in synonyms.split()}


FILE_FIELDS = {"size": "st_size", "modification": "st_mtime", "modified": "st_mtime",
               "permission": "st_mode", "permissions": "st_mode", "owner": "st_uid",
               "inode": "st_ino", "timestamp": "st_mtime"}

# Common C abbreviations that are difficult to infer from individual words.
IDIOMS = {
    "process id": "pid", "environment variable": "env", "symbolic link": "link",
    "symlink": "link", "directory": "dir", "change": "ch",
}


def shorthand(q):
    for phrase, short in IDIOMS.items():
        q = re.sub(r"\b" + phrase + r"\b", short, q)
    return "".join(w for w in q.split() if w not in STOP)


def semantic_search(docs):
    """Optional local model. Never download weights or send a query."""
    path = os.environ.get("MANHUNT_MODEL")
    if not path:
        return None
    try:
        if not Path(path).is_dir():
            raise ValueError("MANHUNT_MODEL must name a local model directory")
        os.environ["HF_HUB_OFFLINE"] = "1"
        import numpy as np
        from model2vec import StaticModel
        model = StaticModel.from_pretrained(path)

        def encode(texts):
            v = np.asarray(model.encode(texts), dtype=np.float32)
            return v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-9)

        vectors = encode([d["blurb"] for d in docs])
        return lambda q: (vectors @ encode([q])[0]).tolist()
    except Exception as error:
        print(f"Using keyword search only ({error})", file=sys.stderr)
        return None


class Catalog:
    def __init__(self, docs):
        self.docs = docs
        self.semantic = semantic_search(docs)
        self.names = [aliases(d) for d in docs]
        self.links = {page_id(d).lower(): i for i, d in enumerate(docs)}
        self.lengths = [sum(d["body"].values()) for d in docs]
        self.avg = sum(self.lengths) / len(docs) or 1
        df = Counter()
        for i, d in enumerate(docs):
            for name in self.names[i]:
                self.links.setdefault(f"{name}({d['sec']})", i)
            df.update(d["head"].keys() | d["body"].keys())
        self.idf = {t: math.log(1 + (len(docs) + 1) / (n + 0.5)) for t, n in df.items()}

    def related(self, doc):
        linked = dict.fromkeys(self.links.get(r.lower()) for r in doc["refs"])
        return [self.docs[i] for i in linked if i is not None and self.docs[i] is not doc]

    def rank(self, query, limit):
        q, sec = lookup(query)
        q = q.lower()
        if not q:
            return []
        terms = list(concepts(q))
        words = re.findall(r"\w+", q)
        symbols = {w for w in words if "_" in w}
        if "file" in words and not set(words) & {"change", "set", "update", "resize"}:
            symbols.update(FILE_FIELDS[w] for w in words if w in FILE_FIELDS)
        candidates = {"".join(words), "_".join(words), shorthand(q)}
        if "current" in words and "time" in words and "file" not in words:
            candidates.add("time")
        if "split" in words and "string" in words and "wide" not in words:
            candidates.update(("strtok", "strsep"))
        if "parse" in words and set(words) & {"int", "integer"}:
            candidates.add("strtol")
        scores = []
        for i, d in enumerate(self.docs):
            head, body = d["head"], d["body"]
            norm = 1.4 * (0.25 + 0.75 * self.lengths[i] / self.avg)

            def weight(t):
                count = body.get(t, 0)
                return self.idf.get(t, 0) * (2.5 * (t in head) + 2.4 * count / (count + norm))

            score, hits = 0, 0
            for term, syns in terms:
                direct = weight(term)
                alternative = max((weight(t) for t in syns), default=0)
                score += max(direct, 0.4 * alternative)
                hits += bool(direct)
            scores.append(score * (0.35 + 0.65 * hits / max(1, len(terms))))

        peak = max(scores) or 1
        base = [s / peak for s in scores]
        if self.semantic:
            similarity = self.semantic(q)
            floor = sorted(similarity, reverse=True)[min(200, len(similarity) - 1)]
            span = max(similarity) - floor or 1
            base = [0.55 * k + 0.45 * max(0, s - floor) / span for k, s in zip(base, similarity)]
        # Bound the total cross-reference bonus so common pages can't swamp direct hits.
        bonus = defaultdict(float)
        for i in sorted(range(len(base)), key=base.__getitem__, reverse=True)[:12]:
            for ref in self.docs[i]["refs"]:
                j = self.links.get(ref.lower())
                if j is not None and j != i:
                    bonus[j] += 0.06 * base[i]

        ranked = []
        for i, d in enumerate(self.docs):
            if sec and sec != d["sec"]:
                continue
            names = self.names[i]
            if d["sec"] in TYPE_SECTIONS and not sec and q not in names and q != "struct " + d["page"]:
                continue
            score = base[i] + min(0.15, bonus[i])
            if q in names:
                score += 5 + (q == d["page"].lower())
                if d["sec"] in TYPE_SECTIONS and not sec:
                    score -= 2
            elif q == "struct " + d["page"] and d["sec"] in TYPE_SECTIONS:
                score += 5
            elif candidates & names:
                score += 1.5
            elif set(words) & names:
                score += 0.12
            if symbols and symbols.intersection(s.lower() for s in d["symbols"]):
                score += 1.2
            if q.strip("<>") in d["headers"]:
                score += 1.5
            if error_query(d, q):
                score += 1 + (d["page"] == "errno" and len(words) == 1)
            if q.startswith("o_") and d["page"] == "open" and q.upper() in d["symbols"]:
                score += 1
            if "wide" not in words and "wchar.h" in d["headers"]:
                score *= 0.65
            if "[[deprecated]]" in d["synopsis"].split(");", 1)[0]:
                score *= 0.8
            if score > 0.025:
                ranked.append((score, d))
        ranked.sort(key=lambda pair: -pair[0])
        return [d for _, d in ranked[:limit]]


# ----------------------------------------------------------- quick reference
def error_query(doc, query):
    return next((w.upper() for w in query.split() if w.upper() in doc["errors"]), "")


def synopsis(doc, query):
    """Focus on the named declaration if a page documents several functions."""
    source = doc["synopsis"].split("Feature Test Macro Requirements")[0].strip()
    name = lookup(query)[0].lower()
    if name not in aliases(doc):
        return source
    headers, block = [], []
    for line in source.splitlines():
        if line.lstrip().startswith("#"):
            headers.append(line.strip())
            block = []
        elif line.strip():
            block.append(line)
            if line.rstrip().endswith(");"):
                declaration = textwrap.dedent("\n".join(block))
                if re.search(r"\b" + re.escape(name) + r"\s*\(", declaration, re.I):
                    return ("\n".join(dict.fromkeys(headers)) + "\n\n" + declaration).strip()
                block = []
    return source


def summary(doc, query, width):
    lines = []
    for part in [page_id(doc) + "  " + doc["desc"], synopsis(doc, query),
                 doc["library"], doc["returns"] and "RETURN VALUE\n" + doc["returns"],
                 doc["refs"] and "SEE ALSO\n" + ", ".join(doc["refs"])]:
        if part:
            for line in part.splitlines():
                lines.extend(textwrap.wrap(line, width, subsequent_indent="  ") or [""])
            lines.append("")
    return lines


def fmt(d):
    hdr = " ".join(f"<{h}>" for h in d["headers"])
    return f"{d['sec']}\t{d['page']}\t{d['names'] + '(' + d['sec'] + ')':<36} {hdr:<28} {d['desc']}"


def filtered(docs, query):
    if not query:
        return docs
    if not shutil.which("fzf"):
        return [d for d in docs if query.lower() in fmt(d).lower()]
    lines = [f"{i}\t{fmt(d)}" for i, d in enumerate(docs)]
    r = subprocess.run(["fzf", "--no-sort", "--delimiter=\t", "--nth=4..", "--filter=" + query],
                       input="\n".join(lines), stdout=subprocess.PIPE, text=True,
                       env=dict(os.environ, FZF_DEFAULT_OPTS=""))
    return [docs[int(row.split("\t", 1)[0])] for row in r.stdout.splitlines()]


@lru_cache(maxsize=12)
def page_lines(path, width):
    text = render(path, max(width, 40))
    lines = []
    for line in text.splitlines():
        lines.extend(textwrap.wrap(line, width, subsequent_indent="    ") or [""])
    return lines or ["Unable to render this page."]


HELP = """manhunt    C reference
Navigation
  j / k       Down / up
  g / G       First / last
  Ctrl-D/U    Half page down / up
  Ctrl-F/B    Page down / up
  q or h      Back one step
  qq          Quit
  Ctrl-O/I    History back / forward
  :           New search (try stat, 2 read, file size)
  r           Browse related pages from SEE ALSO

Results
  / or i      Filter these results
  Enter or l  Open selected manual
  J / K       Scroll the quick reference

Manual
  /           Find text on the page
  n / N       Next / previous match
  s           Synopsis
  R           Return value
  E           Errors
  e           Examples

Prompts
  Enter       Apply input
  Esc         Cancel input
  Ctrl-U      Clear input
  Up / Down   Recall earlier searches at the : prompt"""


@dataclass
class View:
    title: str
    rows: list
    kind: str = "results"
    pos: int = 0
    scroll: int = 0
    pattern: str = ""

    @property
    def doc(self):
        return self.rows[self.pos] if self.rows else None

    @property
    def query(self):
        return self.title.split(" /", 1)[0]


def jump(lines, start, pattern, direction=1, heading=False):
    for step in range(1, len(lines) + 1):
        i = (start + step * direction) % len(lines)
        if heading:
            if lines[i].strip() in pattern:
                return i
        elif pattern.casefold() in lines[i].casefold():
            return i
    return None


def draw(screen, view, prompt, message):
    """Draw one frame and return the scrollable lines and viewport height."""
    import curses
    height, width = screen.getmaxyx()
    screen.erase()
    width = max(1, width - 1)
    height = max(1, height - 2)

    def put(y, x, text, attr=0, limit=width):
        try:
            screen.addnstr(y, x, text, min(limit, width - x), attr)
        except curses.error:
            pass  # A resize or a double-width glyph can cross the edge.

    title = view.title
    hint = "j/k move   / filter   Enter open   r related   : search   ? help   qq quit"
    if view.kind in ("page", "help"):
        hint = "/ find   n/N next/prev   r related   : search   ? help   q back"
        if view.kind == "help":
            lines, hint = HELP.splitlines(), "j/k scroll   q back"
        else:
            lines = page_lines(view.doc["path"], width)
        view.scroll = max(0, min(view.scroll, len(lines) - 1))
        title += f"   {view.scroll + 1}/{len(lines)}"
        for i, line in enumerate(lines[view.scroll:view.scroll + height], 1):
            attr = curses.A_BOLD if line.isupper() else 0
            if view.pattern and view.pattern.casefold() in line.casefold():
                attr = curses.A_REVERSE
            put(i, 0, line, attr)
    else:
        lines = []
        count = len(view.rows)
        title += f"   {view.pos + 1 if count else 0}/{count}"
        side = width >= 74
        split = width * 2 // 5 if side else 0
        list_height = height if side or height < 10 else height // 2
        start = max(0, min(view.pos - list_height // 2, count - list_height))
        name = lookup(view.query)[0]
        for i, d in enumerate(view.rows[start:start + list_height], start):
            label = page_id(d)
            if name.lower() in aliases(d) and name.lower() != d["page"].lower():
                label = name + " in " + label
            put(i - start + 1, 0, label + "  " + d["desc"],
                curses.A_REVERSE if i == view.pos else 0, split - 1 if side else width)
        if not view.doc:
            put(1, 0, "No matches. Use : to search again." if view.title else "Type : to search.")
        elif side or height > list_height:
            offset = 0 if side else list_height
            available = height - offset
            quick = summary(view.doc, view.query, width - split)
            view.scroll = max(0, min(view.scroll, len(quick) - available))
            for i, line in enumerate(quick[view.scroll:view.scroll + available], offset + 1):
                put(i, split, line, curses.A_BOLD if line.startswith("#") or line.isupper() else 0)
        height = list_height

    put(0, 0, "manhunt   " + title, curses.A_BOLD)
    status = (prompt + "_")[-width:] if prompt else message or hint
    put(height + 1, 0, status.ljust(width), curses.A_REVERSE)
    return lines, height


def browser(screen, catalog, query, limit):
    import curses
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    enter = ("\n", "\r", curses.KEY_ENTER)
    back, forward = [], []
    history = [query] if query else []
    view = View(query, catalog.rank(query, limit))
    prompt, message, last_q = "" if query else ":", "", False
    previous, history_pos = view, len(history)

    def visit(new):
        nonlocal view
        if view.title:
            back.append(view)
        forward.clear()
        view = new

    while True:
        lines, height = draw(screen, view, prompt, message)
        key = screen.get_wch()
        if key == curses.KEY_RESIZE:
            continue
        message = ""
        if prompt:
            # Prompt input is literal, including q, j, k and other navigation keys.
            if key == "\x1b":
                view, prompt = previous, ""
                continue
            if key in enter:
                mode, text = prompt[0], prompt[1:].strip()
                prompt = ""
                if not text:
                    view = previous
                elif mode == ":":
                    history.append(text)
                    visit(View(text, catalog.rank(text, limit)))
                elif view.kind == "page":
                    view.pattern = text
                    target = jump(lines, view.scroll - 1, text)
                    if target is None:
                        message = "No match for " + text
                    else:
                        view.scroll = target
                else:
                    back.append(previous)
                    forward.clear()
                continue
            if key == "\x15":
                prompt = prompt[0]
            elif key in ("\b", "\x7f", curses.KEY_BACKSPACE):
                prompt = prompt[:-1] or prompt[0]
            elif key in (curses.KEY_UP, curses.KEY_DOWN) and prompt[0] == ":":
                history_pos += -1 if key == curses.KEY_UP else 1
                history_pos = max(0, min(history_pos, len(history)))
                prompt = ":" + (history[history_pos] if history_pos < len(history) else "")
            elif isinstance(key, str) and key.isprintable():
                prompt += key
            if prompt[0] == "/" and previous.kind == "results":
                view = View(previous.title + " /" + prompt[1:], filtered(previous.rows, prompt[1:]))
            continue

        if key == "q" and last_q:
            return
        last_q = key == "q"
        if key in ("q", "h", "\x1b", "\x0f"):
            if back:
                forward.append(view)
                view = back.pop()
            if last_q:
                message = "Press q again to quit"
        elif key == "\t":
            if forward:
                back.append(view)
                view = forward.pop()
        elif key == "?":
            visit(View("Keys", [], "help"))
        elif key == ":" or (key in ("/", "i") and view.kind != "help"):
            previous, prompt, history_pos = view, ":" if key == ":" else "/", len(history)
        elif key == "r" and view.doc:
            related = catalog.related(view.doc)
            if related:
                visit(View("Related to " + page_id(view.doc), related))
            else:
                message = "No related pages in the index"
        elif view.kind == "results" and view.doc and (key in enter or key == "l"):
            code = error_query(view.doc, view.query)
            page = View(page_id(view.doc), [view.doc], "page", pattern=code)
            if code:
                body = page_lines(view.doc["path"], max(1, screen.getmaxyx()[1] - 1))
                page.scroll = next((i for i, line in enumerate(body)
                                    if line.strip().split()[:1] == [code]), 0)
            visit(page)
        elif view.kind == "results" and key in ("J", "K"):
            view.scroll += 1 if key == "J" else -1
        elif view.kind == "page" and key in ("s", "R", "E", "e", "n", "N"):
            sections = {"s": ("SYNOPSIS",), "R": ("RETURN VALUE", "RETURN VALUES"),
                        "E": ("ERRORS",), "e": ("EXAMPLES", "EXAMPLE")}
            if key in sections:
                target = jump(lines, -1, sections[key], heading=True)
                message = "" if target is not None else "No " + sections[key][0] + " section"
            elif view.pattern:
                target = jump(lines, view.scroll, view.pattern, -1 if key == "N" else 1)
                message = "" if target is not None else "No match for " + view.pattern
            else:
                target, message = None, "Use / to find text first"
            if target is not None:
                view.scroll = target
        else:
            half = max(1, height // 2)
            moves = {"j": 1, "k": -1, curses.KEY_DOWN: 1, curses.KEY_UP: -1,
                     "\x04": half, "\x15": -half, " ": height, "\x06": height, "\x02": -height,
                     curses.KEY_NPAGE: height, curses.KEY_PPAGE: -height}
            delta = moves.get(key, 0)
            if view.kind == "results":
                end = max(0, len(view.rows) - 1)
                view.pos = max(0, min(end, view.pos + delta))
                if key in ("g", "G"):
                    view.pos = 0 if key == "g" else end
                view.scroll = 0
            else:
                view.scroll += delta
                if key in ("g", "G"):
                    view.scroll = 0 if key == "g" else max(0, len(lines) - height)


def main():
    ap = argparse.ArgumentParser(prog="manhunt", description=__doc__,
        epilog="Run without a query to start searching. Use : for a new search, r for related "
               "pages, ? for keys, q to go back and qq to quit.")
    ap.add_argument("-n", type=int, default=30, help="maximum results (default 30)")
    output = ap.add_mutually_exclusive_group()
    output.add_argument("-l", "--list", action="store_true", help="print ranked results")
    output.add_argument("-s", "--synopsis", action="store_true", help="print the top match's C synopsis")
    ap.add_argument("query", nargs="*", help="phrase, function, section and name, or index to refresh")
    args = ap.parse_args()
    if args.n < 1:
        ap.error("-n must be positive")
    query = " ".join(args.query).strip()
    interactive = (not args.list and not args.synopsis and sys.stdout.isatty()
                   and sys.stdin.isatty() and os.environ.get("TERM") != "dumb")
    if not query and not interactive:
        ap.error("provide a search phrase or function name")
    refresh = query == "index" and not (args.list or args.synopsis)
    docs = load_index(verbose=refresh)
    if refresh:
        return
    catalog = Catalog(docs)
    if interactive:
        import curses
        os.environ.setdefault("ESCDELAY", "30")
        curses.wrapper(browser, catalog, query, args.n)
        return
    matches = catalog.rank(query, args.n)
    if args.synopsis:
        if not matches:
            sys.exit("No matches.")
        result = synopsis(matches[0], query)
        if not result:
            sys.exit("No synopsis in " + page_id(matches[0]))
        print(result)
    else:
        print("\n".join(map(fmt, matches)) if matches else "No matches.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        pass
    except OSError as error:
        sys.exit(f"manhunt: {error}")
