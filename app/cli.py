"""Admin CLI.  python -m app.cli init | seed data/aura_salon.json | info <slug>"""
from __future__ import annotations

import json
import sys

from .booking import Receptionist
from .db import Db
from .seed import load_business


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    db = Db()
    cmd, args = argv[0], argv[1:]
    if cmd == "init":
        db.init_schema()
        print("schema ready")
    elif cmd == "seed":
        db.init_schema()
        for path in args:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            load_business(db, data)
            print(f"loaded {data['slug']} from {path}")
    elif cmd == "info":
        print(json.dumps(Receptionist.for_slug(db, args[0]).business_info(), indent=2))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))