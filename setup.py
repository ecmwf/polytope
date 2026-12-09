import sys

from setuptools import setup
from setuptools_rust import RustExtension

# Detect if we're only asking for version info (e.g. during packaging)
is_version_query = any(arg in sys.argv for arg in ["--version", "--name"])

if not is_version_query:
    print("Building rust bindings version.")

rust_extensions = [
    RustExtension(
        "polytope_feature.polytope_rs",
        path="rust/Cargo.toml",
        debug=False,
    )
]

setup(rust_extensions=rust_extensions)
