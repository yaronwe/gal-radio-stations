# Gal Radio stations

`stations.json` is the station list the Gal Radio app downloads. The app reads it from:

https://raw.githubusercontent.com/yaronwe/gal-radio-stations/main/stations.json

Don't edit this file by hand. Change the stations in the gal-radio app repo, raise the version, export the file with `dart run tool/export_stations.dart`, and replace it here. The steps are in `stations/README.md` in the app repo.
