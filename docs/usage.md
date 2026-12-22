# Using Agile Rates

Use the header to switch between Prices, Plan and Usage. In narrow windows the
switcher moves to the bottom. Press **?** to see keyboard shortcuts, including
chart navigation. The app remembers the selected workspace and Plan settings.

For a one-off launch into a particular workspace, use `--tab prices`, `--tab plan`, or `--tab usage`. This does not replace the workspace remembered for normal launches.

## Planning a run

Choose a **Run time** in half-hour steps and use **Finish within** to
set the deadline. Plan checks starting now, each future half-hour boundary and
the last possible start that finishes on time. It weights each rate by the
minutes spent in that interval. For example, a one-hour run from 15:20 uses
10 minutes at the 15:00 rate, 30 at the 15:30 rate and 20 at the 16:00 rate.
Ties favour the earliest start.

On wider screens, Plan puts the controls and results above the full-width
chart. A dashed line marks the deadline when it falls inside the forecast.

Select a half-hour on the chart to compare that start with the cheapest run.
The grey line after the deadline remains available for comparison.
Plan flags runs that would finish late. Press Escape while
the chart has focus or use the clear button to dismiss the comparison.
For appliances with whole-hour timers, Plan shows how long to delay the start
or finish, the resulting times and any price difference.

## Usage history

Usage keeps detailed half-hour readings for up to 120 days and compact local daily totals for up to five years. The longer views compare complete periods and deliberately avoid attributing seasonal changes to weather or another cause. This account-specific archive stays in the application's local cache and is replaced when the configured account changes. Available history can be shorter after moving home or replacing a meter because the app does not combine independent supplies or meter serials.

The rolling 30-day price chart in Usage offers 6-month, 12-month and 24-month
views when enough history exists and they show distinct periods,
alongside **All** for the full history. The first 29 days of readings establish the initial average. Shorter histories show their available span without
a period selector. Each daily point divides the preceding 30 days' matched
energy charges by their consumption; standing charges are excluded. Windows
with missing readings or rates appear as gaps. Click or drag sideways across the chart, or use Left,
Right, Home, and End to inspect dates. The first history refresh after upgrading
backfills historical half-hour readings and tariffs and can take longer than
normal; subsequent refreshes use a seven-day overlap. Once a week, automatic refresh also
rechecks older gaps within the last 120 days, fetching only affected ranges within
one 14-day span. Toolbar Refresh triggers this bounded recheck immediately.
In Preferences, **Recheck Older History** checks gaps across the stored
five-year archive with the same limit. Repeat it to work through further gaps.
Complete older days stay cached. Missing readings are never treated as zero usage.
Only daily cost totals are retained
for the longer history, alongside the existing consumption archive.

### Account scope

Accounts with several properties or independent active electricity supplies are not currently supported. Account auto-detection uses the first active electricity tariff agreement returned by the Octopus API. Usage history uses the first active electricity meter point for which consumption is available and, where that meter point lists several meters, chooses the meter with the most returned samples. The app does not aggregate properties or independent supplies, and the selected tariff and usage may therefore depend on the API ordering for such accounts. Choose the tariff manually if necessary, but do not treat the usage or spend views as whole-account totals.

## Changing your tariff or region

1.  Click the menu button in the top-right corner of the application window.
2.  Select **Preferences**.
3.  Choose your desired tariff type, region, and tariff from the available selectors.

The application will automatically refresh the price data when settings are changed.
