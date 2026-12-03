# Profile-like engine integration (v8)

## Target and evidence

The user supplied `AutoBuffTrangCaNhan_Khach_VPS.exe` (SHA-256
`b10be77b0a517cc5101f8d6f55116341f9e1f1e75a9ff00e197ba58b448ddd28`).
REA 6.10.1 artifact inspection: `ev_be95c5c9def9d642eeccedaa714f846e48fc4d2c2b04bf756ec1fbf2da7fb4a4`.
Selected safe extraction: `ev_5c06bc58e96eb77297eb3f3097c2edf6b8121c1bc2eca8fce509dc256d6ca6df`.
The Python 3.14 entrypoint was inspected with Python's `marshal` / `dis`
without executing its code; this is supplemental static evidence, not REA
runtime observation. The engine binary, account files and licenses are not
copied into this repository or the receiver distribution.

Observed static contract:

- Tool identity: `AutoBuffTrangCaNhan_Khach`; `mode=homepage`; API port 18802.
- GET `/api/status`: `tool`, `license_valid`, `pool_size`.
- GET `/api/slots`: `mode`, `orders`.
- POST `/api/order`: `target_name`, `amount` (accepted quota alias).
- GET `/api/order/{id}`: `order_id`, `status`, `added_likes`, `message`.
- Order creation allocates `TCN`-prefixed IDs and supports queued scouting;
  failed scouting sets `status=ERROR` and `message`.
- Profile scouting does not require Moments posts.

## Safety and compatibility

- Receiver v8 defaults to a Tk desktop UI (`desktop.py`), port 18802.
  The console entrypoint (`buff_like.py`) remains available.
- Keep the existing per-PC `%LOCALAPPDATA%/ChaySKBuffLike/state.json`.
  Exclusive journal locking prevents concurrent receiver processes.
- Legacy port 18801 and `AutoBuffDoHot_Khach` / `moments` remain supported.
  An existing engine ID is not polled against a different engine type. Old
  v7 journal entries without `engineTool` are treated as legacy orders.
- Missing IDs on the same engine type retain v7 last-saved-progress recovery.
  Unreported progress before a crash can still cause overdelivery.
- A known HTTP 400/422 rejection is reported for review without retry. A
  network timeout, HTTP 5xx or malformed response after POST remains ambiguous:
  never automatically resubmit or claim it was definitely stopped.
- Engine terminal errors send bounded `engineStatus` / `engineMessage` to web.
  No automatic financial writes or refunds. Reports remain generation-fenced.
- GUI network and journal writes run in one background worker; all Tk calls
  stay on the UI thread. Stopping waits for the current request to finish and
  never sends a stop command to engine. Password is only kept in memory.

## Verification boundary

Unit tests and an isolated localhost HTTP engine fixture cover the adapter,
error delivery and no duplicate POST. UI smoke tests open and close without
network requests. These checks do not prove actual game delivery, licensed
engine readiness, or live crash recovery on the user's PC.
