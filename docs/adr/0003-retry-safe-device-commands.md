# 0003: Device commands are safe to retry

**Decision.** PLC commands carry a sequence number and are acknowledged by the PLC copying it back;
a repeated sequence is not re-executed. Instrument queries carry a tag the instrument echoes; a reply
with another tag is a stale buffer and is refused. Calibration writes absolute setpoints, never
relative steps.

**Consequences.** Timeouts and lost acknowledgements cost time but cannot double-apply a trim or
attribute a previous unit's reading (naive baseline: hundreds of misattributed rows per shift).
Requires the tag/sequence convention in the station's device configuration. For instruments without
it, use `*CLS` before each query and accept the weaker guarantee.
