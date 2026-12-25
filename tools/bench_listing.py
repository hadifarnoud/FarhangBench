"""CPU time and response size of ``GET /api/items`` on the real handler: ``python3 tools/bench_listing.py``.

``--repo`` points at another checkout (e.g. ``git archive <base> | tar -x -C /tmp/base``) to compare two versions
with the same script. CPU time is ``time.process_time`` over the whole process (server threads plus the small cost
of the client reading the body), so a loaded machine doesn't inflate it the way wall-clock time would.
"""

import argparse
import gzip
import statistics
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--runs", type=int, default=7)
    args = ap.parse_args()
    repo = Path(args.repo).resolve()
    sys.path.insert(0, str(repo))
    from farhang.review import ReviewStore, make_handler

    store = ReviewStore(repo / "data", Path(tempfile.mkdtemp()) / "validation")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/items?reviewer=bench"

    def get(encoding):
        req = urllib.request.Request(url, headers={"Accept-Encoding": encoding} if encoding else {})
        t0 = time.process_time()
        with urllib.request.urlopen(req) as resp:
            body, used = resp.read(), resp.headers.get("Content-Encoding")
        return time.process_time() - t0, body, used

    cold, raw, _ = get(None)
    print(f"cold request (first after start): {cold:.3f} s CPU")
    for label, encoding in (("no Accept-Encoding", None), ("Accept-Encoding: gzip", "gzip")):
        times = []
        for _ in range(args.runs):
            cpu, body, used = get(encoding)
            times.append(cpu)
        print(f"warm, {label}: median {statistics.median(times):.3f} s CPU "
              f"(min {min(times):.3f}, max {max(times):.3f}, n={args.runs}); "
              f"{len(body):,} bytes on the wire, Content-Encoding={used}")
        if used == "gzip":
            assert len(gzip.decompress(body)) == len(raw)
    print(f"body: {len(raw):,} bytes raw; {len(gzip.compress(raw, 6)):,} bytes if gzipped at level 6")
    server.shutdown()


if __name__ == "__main__":
    main()
