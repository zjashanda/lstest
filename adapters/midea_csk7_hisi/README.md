# Midea CSK7 + HiSi/WS63 project adapter

This is an isolated project adapter for LING-162. It does not replace or fork
`lstest`, `burner`, or `device-io` and it performs no hardware writes.

- `profile.json` is a run-scoped contract. Ports, device identity, assets,
  cloud values, runtime and supervisor are intentionally placeholders until
  PVM1003 preflight.
- `adapter.py` validates the contract and parses evidence: CSK7 ROM/MD5/flash
  markers plus post-burn version, HiSi/WS63 optLog with 8/8 parts and tolerant
  UTF-8/GB18030 decoding, dynamic device-io role maps, and separate OTA failure
  categories.
- The eventual executor must call burner’s existing `venusa-uart` and
  `hisi-burntool` drivers and device-io’s resolved role map. It must record
  the CSK7 `boot.on -> power.on -> boot.off -> tool start` ordering in the
  burner receipt; this adapter never simulates that as a hardware pass.

Run the deterministic tests:

```bash
PYTHONPATH=midea_csk7_hisi python3 -m unittest discover -s midea_csk7_hisi -p 'test_*.py'
```
