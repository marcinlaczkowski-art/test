"""Zapis do Parquet partiami (bufor w pamieci -> plik co --flush-s) + podsumowanie dla strony ml.html + sprzatanie starych dni."""
import json
import os
import shutil
import time
from pathlib import Path


def day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


class PartWriter:
    """Wiersze (dict) jednej tabeli -> {root}/{table}/RRRR-MM-DD/HHMMSS-<n>.parquet. Schemat staly (kolumny + typy pyarrow)."""

    def __init__(self, root, table, schema, clock=time.time):
        self.root, self.table, self.schema, self.clock = Path(root), table, schema, clock
        self.rows, self.n_files, self.n_rows = [], 0, 0

    def add(self, row):
        self.rows.append(row)

    def flush(self):
        if not self.rows:
            return None
        import pyarrow as pa
        import pyarrow.parquet as pq
        rows, self.rows = self.rows, []
        cols = {name: [r.get(name) for r in rows] for name in self.schema.names}
        tab = pa.Table.from_pydict(cols, schema=self.schema)
        now = self.clock()
        d = self.root / self.table / day(now)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{time.strftime('%H%M%S', time.gmtime(now))}-{self.n_files}.parquet"
        tmp = p.with_suffix(".tmp")
        pq.write_table(tab, tmp, compression="zstd")
        os.replace(tmp, p)
        self.n_files += 1
        self.n_rows += len(rows)
        return p


def prune_days(root, keep_days, now=None):
    """Usuwa katalogi dni starsze niz keep_days we wszystkich tabelach."""
    cutoff = day((now or time.time()) - keep_days * 86400)
    root = Path(root)
    for table in root.iterdir() if root.exists() else []:
        if not table.is_dir():
            continue
        for dd in table.iterdir():
            if dd.is_dir() and dd.name[:4].isdigit() and dd.name < cutoff:
                shutil.rmtree(dd, ignore_errors=True)


def disk_usage(root):
    """{tabela: {dni, pliki, MB}}"""
    out = {}
    root = Path(root)
    for table in sorted(root.iterdir()) if root.exists() else []:
        if not table.is_dir():
            continue
        files = list(table.rglob("*.parquet"))
        out[table.name] = {"days": len({f.parent.name for f in files}), "files": len(files),
                           "mb": round(sum(f.stat().st_size for f in files) / 1e6, 1)}
    return out


def write_summary(out_dir, name, data):
    """{out_dir}/ml_{name}_summary.json (kazda usluga swoj plik - bez wyscigu zapisow); strona ml.html czyta je przez /live/."""
    p = Path(out_dir) / f"ml_{name}_summary.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({**data, "updated": int(time.time())}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
