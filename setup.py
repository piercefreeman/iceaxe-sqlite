from pathlib import Path

from Cython.Build import cythonize
from setuptools import setup


pyx_sources = sorted(str(path) for path in Path("iceaxe_sqlite").rglob("*.pyx"))

if not pyx_sources:
    raise RuntimeError("No Cython sources found under iceaxe_sqlite")

setup(
    name="iceaxe_sqlite",
    ext_modules=cythonize(pyx_sources, annotate=True, language_level="3"),
)
