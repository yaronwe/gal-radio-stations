# Gal Radio stations

`stations.json` is the station list the Gal Radio app downloads. The app reads it from:

https://raw.githubusercontent.com/yaronwe/gal-radio-stations/main/stations.json

Don't edit this file by hand. Change the stations in the gal-radio app repo, raise the version, export the file with `dart run tool/export_stations.dart`, and replace it here. The steps are in `stations/README.md` in the app repo.

## Pages the app links to

- `privacy-policy.md`: the privacy policy.
- `open-source-licenses.html`: licenses of the software in the app. Don't edit it by hand: the app repo writes it with `dart run tool/export_licenses.dart`.

## Daily check

The **Check stations** workflow tests every stream once a day.

- **A stream is broken and a working replacement was found:** it opens a pull request. Listen to the new link, then merge to publish it or close to reject it.
- **No safe replacement:** it lists the station in the "Broken stations" issue.
- Nothing is published without a merge.

To run it now: Actions → Check stations → Run workflow. To test the notifications, enter a station id such as `galgalatz` there: it opens a pull request marked `[TEST]`. Close that one, don't merge it.

On your computer, `python3 tools/check_stations.py --dry-run` prints the report and changes nothing.

After merging a fix, run `dart run tool/import_stations.dart` in the app repo so the app's built-in list gets it too.
