# Open map of the navigation laboratory

`lucca.json.gz` is an extract of OpenStreetMap for a small area of Lucca, 28 December 2026.
© OpenStreetMap contributors, Open Database License 1.0, https://www.openstreetmap.org/copyright.
Every picture drawn from it must keep the note "© OpenStreetMap contributors".

`NotoSans-Regular.ttf` is Noto Sans, SIL Open Font License 1.1, text in `OFL.txt`.

Query, for one request to a public Overpass server, box 43.8300,10.4800,43.8560,10.5250:

    [out:json][timeout:90];
    (way["highway"](BOX); way["natural"~"water|wood|scrub|grassland"](BOX);
     way["waterway"~"river|canal|stream"](BOX); way["leisure"~"park|garden|pitch"](BOX);
     way["landuse"~"grass|forest|cemetery|recreation_ground|industrial|farmland|meadow"](BOX);
     way["railway"="rail"](BOX); way["building"](BOX);
     way["historic"="citywalls"](BOX); way["barrier"="city_wall"](BOX););
    out body geom qt;

Then: `python3 -I lab/navigation_data.py raw.json lab/navigation_map/lucca.json.gz "Lucca, Toscana"`.
The kit works offline with the file above. No licensed navigation data is used.
