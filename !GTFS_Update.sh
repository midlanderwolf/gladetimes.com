cd /root/bustimes.org

echo "Importing other GTFS feeds"
docker compose exec web python ./manage.py import_gtfs_ember
docker compose exec web python ./manage.py import_gtfs_flixbus
docker compose exec web python ./manage.py import_gtfs_feed all
echo "Other GTFS feeds import complete"