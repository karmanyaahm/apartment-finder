"""modemix_gate: the only code that knows the ModeMix API key and URL.

A standalone package: imports nothing from aptfinder, and aptfinder never imports it (it runs it as a subprocess,
`python -m modemix_gate`, JSON on stdin and stdout). Every request is reserved in a ledger shared by every checkout on
this machine before it is sent, and refused once the ledger holds as many rows as the cap file says. No retries.
"""

from .gate import Gate, GateError, main  # noqa: F401
