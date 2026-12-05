import sys

if sys.version_info < (3, 10):
    version = f"{sys.version_info[0]}.{sys.version_info[1]}"
    print(f"Dexraflow needs Python 3.10 or newer. You have {version}.", file=sys.stderr)
    raise SystemExit(1)

from setuptools import setup

setup()
