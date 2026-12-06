# Daedalus device dashboard

Enable **Read-only cloud telemetry** and open the coffee machine under **Settings → Devices & services → Devices**. The device page shows machine status, accessories, alarms and counters as the corresponding data arrives. The **Idle** diagnostic reflects the last available operating state. **Attached accessory** summarizes the accessory and peripheral flags. It is unavailable when the flags are missing or disagree. The machine’s **Step description** appears when the shadow includes it. Numeric progress fields remain raw codes.

| Timestamp | Meaning |
| --- | --- |
| Last report | Timestamp attached to the operating state in the machine’s cloud shadow |
| Statistics updated | Newest field timestamp attached to the published counters or time buckets |
| Last status read | When Home Assistant last received a usable status shadow |
| Last statistics read | When Home Assistant last read usable brewing statistics |

Enable the two read timestamps under the device's disabled diagnostic entities if you want to track every successful poll. Home Assistant can read the same report many times. An older report timestamp by itself does not establish that the appliance is offline. If the cloud stops providing readings, their entities become unavailable. LAN connectivity is shown independently.

## Add the optional Lovelace card

1. Edit a Home Assistant dashboard, add a **Manual** card, and paste the [example YAML](daedalus-device-card.yaml).
2. Copy the entity IDs from your machine's device page. Replace the example ID in both places on each row. Remove any rows you do not want.
3. If an Aromatic recipe counter was previously registered as disabled, enable it on the device page before adding it. The verified IDs are 1 for Espresso, 8 for Latte Macchiato, 15 for Cappuccino Mix and 31 for Galão. Existing registry IDs and settings carry over.

The card uses built-in rows and hides missing or unavailable readings. A reported zero remains visible. The **LAN connected** row stays visible during a disconnect.
