# Attended ECAM47080 Espresso pilot

The pilot covers the Eletta Ultra ECAM47080 with Wi-Fi firmware 1.1.25, cloud agent 1.0.9 and an EU owner account. It uses the Espresso recipe and Profile 1 with the default quantities from an observed appliance run. The pilot starts disabled and requires an attended test of this integration before release. [Model and protocol evidence](https://github.com/sk7n4k3d/delonghi-daedalus-ha/issues/12)

## Run an attended test

1. Enable read-only cloud telemetry, verify the local connection certificate, and enable the **ECAM47080 Espresso pilot** in the integration options.
2. With the machine owner present, put a cup under the standard coffee spout and check the water tank, beans, tray and grounds container.
3. Check that the machine is idle and that no accessory is attached. On the device page, check that **Last report** shows a report from the last two minutes, **Recipe** shows **Espresso**, and **Profile** shows **Profile 1**. Press **Brew** once as a Home Assistant administrator.
4. Observe the preparation start and finish at the machine. Record the Home Assistant result and whether the machine completed exactly one Espresso. A matching reply records acceptance. The device must report a new Idle state before the next request.

The button requires recent machine-reported status, a connected local session, compatible firmware and clear alarms. Home Assistant checks readiness again when the button is pressed. A timeout or connection loss leaves the attempt pending across a reload or restart. Inspect the machine before turning the pilot option off and on to clear a pending attempt.

The current pilot covers one preparation. Stop, power, additional profiles and recipes, and quantity, intensity and temperature overrides each require an attended validation before they can be added.
