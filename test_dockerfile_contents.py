"""Guards against the Docker image silently missing code or system libraries.

Render builds only the files listed in the Dockerfile COPY line. If a module the
app imports is missing there (or a needed system library is dropped), the
deploy either fails or a feature breaks at runtime. These checks catch that in
the GitHub test run before merging.
"""
import ast
import os
import re
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))


def _dockerfile():
    with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as fh:
        return fh.read()


def _copied_modules():
    copied = set()
    for line in _dockerfile().splitlines():
        if line.startswith("COPY ") and line.rstrip().endswith("./"):
            copied.update(p for p in line.split()[1:-1] if p.endswith(".py"))
    return copied


def _local_imports(path, local):
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    found = set()
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module.split(".")[0]]
        found.update(n + ".py" for n in names if n + ".py" in local)
    return found


class DockerfileContentsTest(unittest.TestCase):
    def test_every_imported_local_module_is_copied(self):
        local = {f for f in os.listdir(ROOT) if f.endswith(".py") and " " not in f}
        needed, queue = set(), ["wsgi.py"]
        while queue:
            mod = queue.pop()
            if mod in needed:
                continue
            needed.add(mod)
            queue.extend(_local_imports(os.path.join(ROOT, mod), local) - needed)
        missing = sorted(needed - _copied_modules())
        self.assertEqual(missing, [], f"Add these to the Dockerfile COPY line: {missing}")

    def test_system_libraries_for_pdf_features(self):
        text = _dockerfile()
        for pkg in ("ghostscript", "poppler-utils", "tesseract-ocr", "libpango-1.0-0", "libpangoft2-1.0-0", "libharfbuzz-subset0"):
            self.assertRegex(text, rf"\b{re.escape(pkg)}\b", f"Dockerfile must install {pkg}")

    def test_no_duplicate_upload_copies(self):
        dupes = [f for f in os.listdir(ROOT) if re.search(r" \(\d+\)", f)]
        self.assertEqual(dupes, [], f"Delete duplicate uploaded files: {dupes}")


if __name__ == "__main__":
    unittest.main()
