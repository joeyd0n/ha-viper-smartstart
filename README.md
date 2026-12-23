# Viper SmartStart for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

> **WARNING: This integration was completely vibe coded by AI based on a hand-written Python script. It works, but review the code at your own discretion. Use at your own risk.**

A Home Assistant custom integration for Viper SmartStart vehicle remote start systems.

## Features

- **Remote Start/Stop** - Start or stop your vehicle remotely; shows new state immediately after successful command
- **Lock/Unlock** - Lock or unlock your vehicle doors
- **Vehicle Status** - Monitor battery voltage, door status, ignition, trunk, and hood
- **GPS Location** - Track your vehicle's location on the map
- **Manual Refresh** - Refresh status on-demand to conserve API calls
- **Command Failure Handling** - Command failures surface as errors visible in the UI and to automations

## API Rate Limits

**Important:** The Viper SmartStart API has a limit of approximately 5,000 calls per year. This integration defaults to **manual refresh only** to conserve your API quota. Each status poll uses 2 API calls.

When choosing an automatic polling interval via **Settings** > **Devices & Services** > **Viper SmartStart** > **Configure**, consider: 3600 seconds ≈ 17,500 calls/year (exceeds quota); 14400 seconds ≈ 4,380 calls/year (safe). After remote start commands, the integration automatically refreshes status to verify the action.

## Installation

### HACS (Recommended)

1. Open HACS in Home Assistant
2. Click the three dots menu and select "Custom repositories"
3. Add `https://github.com/joeyd0n/ha-viper-smartstart` with category "Integration"
4. Click "Install"
5. Restart Home Assistant

### Manual Installation

1. Download the latest release
2. Copy the `custom_components/viper_smartstart` folder to your Home Assistant `custom_components` directory
3. Restart Home Assistant

## Configuration

1. Go to **Settings** > **Devices & Services**
2. Click **Add Integration**
3. Search for "Viper SmartStart"
4. Enter your Viper SmartStart credentials
5. Select your vehicle(s)
6. Set refresh interval (0 = manual only, recommended)

You can change the refresh interval anytime via **Settings** > **Devices & Services** > **Viper SmartStart** > **Configure**. Session tokens are automatically refreshed before expiry to ensure commands remain available. If the API still returns an authentication error (401), the integration silently re-authenticates once and retries the request, so commands like remote start, lock, and unlock no longer fail when the session expires. Home Assistant's re-authentication prompt only appears when credentials are genuinely rejected (e.g. your password changed).

## Entities

For each vehicle, the following entities are created:

| Entity Type | Name | Description |
|-------------|------|-------------|
| Switch | Remote Start | Turn on/off to remote start/stop vehicle |
| Button | Lock | Lock the vehicle |
| Button | Unlock | Unlock the vehicle |
| Button | Locate | Update the vehicle's GPS location (needs a module and plan with GPS) |
| Button | Refresh | Manually refresh vehicle status |
| Binary Sensor | Doors Open | Whether any door is open |
| Binary Sensor | Ignition | Whether ignition is on |
| Binary Sensor | Trunk Open | Whether trunk is open |
| Binary Sensor | Hood Open | Whether hood is open |
| Binary Sensor | Door Locks, Alarm Armed, Alarm Triggered, Check Engine, Valet Mode, Panic | Unknown if the vehicle doesn't report them |
| Sensor | Battery Voltage | Vehicle battery voltage |
| Sensor | Cabin Temperature | Unknown if the module doesn't report it |
| Sensor | Cellular Signal | Module's signal strength in dBm (closer to 0 is stronger) |
| Sensor | GPS Satellites, Last GPS Fix, Speed, Heading | From the latest reply, usually to Locate |
| Sensor | Last Known Address | Address Viper last recorded (kept in Home Assistant's history) |
| Sensor (diagnostic) | Module Model, Module Status, Carrier, SIM Status, Firmware, Install Date, Ship Date, Plan Auto-Renew | Read at startup |
| Sensor | Last Updated | When status was last refreshed |
| Sensor | API Calls This Year | Calls made to Viper since January 1 (or since installing) |
| Device Tracker | Location | GPS location of vehicle |

## Tracking API calls

**API Calls This Year** counts every request sent to Viper, including logins and failed requests, and resets on January 1. Viper doesn't publish its own count, so treat it as an estimate: calls from the phone app, other tools, or before this version was installed are not included.

Dashboard cards (replace the entity ID with yours):

```yaml
type: vertical-stack
cards:
  - type: gauge
    name: Viper API calls this year
    entity: sensor.YOUR_CAR_api_calls_this_year
    min: 0
    max: 5000
    severity:
      green: 0
      yellow: 3500
      red: 4500
  - type: statistics-graph
    title: Viper API calls per day
    chart_type: bar
    period: day
    days_to_show: 30
    stat_types:
      - change
    entities:
      - sensor.YOUR_CAR_api_calls_this_year
```

## Services

### `viper_smartstart.refresh`

Manually refresh all vehicle status data.

## Troubleshooting

### Diagnostics
**Settings** > **Devices & Services** > **Viper SmartStart** > three-dot menu > **Download diagnostics** saves which fields Viper sends for your vehicle. Values that aren't known to be harmless, such as location, address and IDs, are replaced by their type. Each download uses 6 API calls per vehicle.

### Icon not showing
The icon ships with the integration, in `custom_components/viper_smartstart/brand`, and needs Home Assistant 2026.3 or later. HACS 2.0.5 and earlier always shows "icon not available" for icons shipped this way. That is fixed in Marketplace, which replaces HACS in Home Assistant 2026.11.

### Sensors show "Unknown"
Not every Viper module answers status reads. When one returns nothing, the integration tries one alternative status command, and also fills the sensors from the reply to each start, lock or unlock command. **Last Updated** only changes when the vehicle actually reported something. If sensors stay unknown, look in the Home Assistant log for `Viper returned no status data`, which includes the reason Viper gave. For the full replies, enable debug logging (they include your vehicle's location, so redact before sharing).

### Remote stop
Viper has a single command that toggles the engine. If your vehicle doesn't report its remote start state, the switch shows the last command for 15 minutes and then becomes unknown. Turning it off while unknown still sends the command, so **only do that when the engine is running, otherwise it will start**.

### Sensors unavailable
The integration preserves previous data during temporary API failures. If sensors remain unavailable, try the manual refresh button.

## Credits

Based on [CornHead764/ha-viper-smartstart](https://github.com/CornHead764/ha-viper-smartstart).

This integration uses the unofficial Viper SmartStart API. Use at your own risk.

## License

MIT License
