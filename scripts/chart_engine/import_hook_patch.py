"""The import hook only claims Pyne modules for the approved PyneCore wheel."""
# ruff: noqa: E501 -- native source lines are preserved verbatim for wheel identity

import hashlib

# The two upstream wheels carry this file with different line endings; pin the
# normalized text, not the raw bytes.
UPSTREAM_IMPORT_HOOK_SHA256 = "00a1c686892f99021a361f027e4cee42087abb5d236d0b37b99eae8ffff34a96"

_BEFORE = (
    "            for py_path in candidates:\n"
    "                if py_path.exists():\n"
    "                    # Stale/foreign bytecode is handled content-based in\n"
    "                    # ``PyneLoader.get_code`` (via the transform sentinel), so there is\n"
    "                    # no per-path cache bookkeeping to do here.\n"
    "                    return importlib.util.spec_from_file_location(\n"
    "                        fullname,\n"
    "                        py_path,\n"
    "                        loader=PyneLoader(fullname, str(py_path))\n"
    "                    )\n"
    "        return None\n"
)
_AFTER = (
    "            for py_path in candidates:\n"
    "                if py_path.exists():\n"
    "                    # Stale/foreign bytecode is handled content-based in\n"
    "                    # ``PyneLoader.get_code`` (via the transform sentinel), so there is\n"
    "                    # no per-path cache bookkeeping to do here.\n"
    "                    # Only a Pyne module (its docstring begins with ``@pyne``) is ours\n"
    "                    # to load: claiming a plain file shadows what the regular finders\n"
    "                    # resolve, notably a compiled extension that ships a same-named\n"
    "                    # stub next to it (``zmq.backend.cython._zmq``), whose import then\n"
    "                    # fails for the rest of the process.\n"
    "                    with open(py_path, 'rb') as handle:\n"
    "                        if not source_starts_with_pyne(handle.read(4096)):\n"
    "                            continue\n"
    "                    return importlib.util.spec_from_file_location(\n"
    "                        fullname,\n"
    "                        py_path,\n"
    "                        loader=PyneLoader(fullname, str(py_path))\n"
    "                    )\n"
    "        return None\n"
)


def patched_import_hook(raw: bytes) -> bytes:
    source = raw.decode().replace("\r\n", "\n")
    if hashlib.sha256(source.encode()).hexdigest() != UPSTREAM_IMPORT_HOOK_SHA256:
        raise ValueError("The upstream import_hook.py identity differs")
    crlf = b"\r\n" in raw
    if source.count(_BEFORE) != 1:
        raise ValueError("Pyne import hook patch location differs")
    source = source.replace(_BEFORE, _AFTER)
    return source.replace("\n", "\r\n").encode() if crlf else source.encode()
