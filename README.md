# Agile Rates

When’s the cheapest time to run the dishwasher? Agile Rates shows half-hourly
electricity prices on GNOME for UK Octopus Energy customers. It supports Agile,
Go, Intelligent Go and day/night tariffs.

![Agile Rates showing the current price and upcoming half-hourly rates](data/octopus-agile-screenshot.png)

## Get started

[Install Agile Rates from Flathub](https://flathub.org/apps/com.nedrichards.octopusagile)
or run this in a terminal.

```bash
flatpak install flathub com.nedrichards.octopusagile
```

Open Agile Rates and choose your tariff and region. **Use My Location** finds
your region on your device without saving your location. You can also connect
your Octopus account to fill in both details. Intelligent Go requires an API key.

- **Prices** shows what you’re paying now and how prices change throughout the day.
- **Plan** finds the cheapest start time. Tell it how long a wash takes and when
  it needs to finish. Select a different start on the chart to compare costs.
- **Usage** shows your smart meter readings and estimated spend. Add your Octopus
  API key and account number in **Preferences**. If you have several properties
  or supplies, the figures won’t cover them all.

Press **?** for keyboard shortcuts. The [user guide](docs/usage.md) explains
appliance timers, price calculations and gaps in your meter history.

## About

Agile Rates is an independent project with no affiliation to Octopus Energy.
It’s [GPL-3.0-or-later](COPYING) and was developed with help from AI coding tools.
See the [development guide](docs/development.md) to build and test it locally.

Supported by Northern Powergrid Open Data. The [electricity region boundaries](data/README.md)
have a [separate licence](data/NORTHERN_POWERGRID_OPEN_DATA_LICENCE_v1.0.txt).
