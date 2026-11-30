# Experimental DL-millcore bean selection over LAN (#109)

This is a hardware-test candidate, not a confirmed fix. Coffee Link's cloud
history contains `0D 06 B9 F0 05 <CRC>` followed by a four-byte timestamp,
without the four-byte ECAM app signature. The reporter also observed that the
official app did **not** change the machine's selected bean over cloud.
The subsequent opcode `0x90` was only described structurally; its contents and
role are unknown, so this experiment does not invent or send it.

The existing `delonghi_coffee.select_bean_profile` (legacy slots 1–7) is unchanged.
The new opt-in service accepts the exact sensor index, without adding/subtracting
one or treating a successful queue as proof of selection:

```yaml
action: delonghi_coffee.select_bean_profile_f0_lan
data:
  config_entry_id: YOUR_CONFIG_ENTRY_ID
  bean_index: 5
```

Only use the entry ID for the test machine. The experiment requires the exact
OEM model `DL-millcore`, the detected command property `data_request`, and a live
LAN session. If these are unavailable the call fails visibly: **no cloud fallback**.
Indices are integers 0–6; in the report Signature is 2 and Harris is 5. Index 0
is the Bean Adapt toggle on this machine, not a coffee profile. Use a known
profile index such as 2 or 5 for this test.

## Packet and transport

The body is `0D 06 B9 F0 <index>`, followed by CRC-16/SPI-FUJITSU (initial 0x1D0F,
big-endian), then the existing packet builder appends its current four-byte
Unix timestamp. The base64-decoded packet is exactly 11 bytes, queued once in
`properties[].property` on `data_request`; no ECAM app signature and no second
compatibility packet are added. The normal Ayla LAN encryption and transport
signature remain intact. “Unsigned” here refers only to the ECAM app suffix,
not to disabling authentication or encryption.

## Hardware validation (orchestrated by the maintainer)

1. Install the candidate integration folder and restart/reload HA. Enable debug
   logging for `custom_components.delonghi_coffee`. Confirm live LAN monitor
   pushes (`lan_active: true`) and the current touchscreen bean.
2. Save the `bean_system` attributes before the call, including which
   `bean_N_raw_params_hex` ends in `01`. Select a different known bean index.
3. Call the service once. Record whether the LAN command is queued and fetched;
   the service only confirms enqueueing, not machine delivery or application.
4. Check the touchscreen, then refresh/reload the entry and compare the selected
   flag. A changed flag and matching touchscreen are the application witness.
5. Report before/after indices and relevant redacted debug lines, including LAN
   liveness. A queued but unchanged machine is a valid negative result; do not
   automatically repeat or add the unknown 0x90 command.

The service arms the existing 90-second post-command refresh. No additional
background task, dependency or production endpoint is introduced.
