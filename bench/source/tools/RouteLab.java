import com.fasterxml.jackson.databind.ObjectMapper;
import com.graphhopper.GHRequest;
import com.graphhopper.GHResponse;
import com.graphhopper.GraphHopper;
import com.graphhopper.GraphHopperConfig;
import com.graphhopper.ResponsePath;
import com.graphhopper.config.LMProfile;
import com.graphhopper.config.Profile;
import com.graphhopper.reader.ReaderElement;
import com.graphhopper.reader.ReaderNode;
import com.graphhopper.reader.osm.OSMInputFile;
import com.graphhopper.reader.osm.SkipOptions;
import com.graphhopper.util.GHUtility;
import com.graphhopper.util.Instruction;
import com.graphhopper.util.PointList;
import com.graphhopper.util.RoundaboutInstruction;
import com.graphhopper.util.Translation;
import com.graphhopper.util.TurnCostsConfig;
import java.io.BufferedReader;
import java.io.File;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/** Private, offline OSM route calculation. The Audi navigation stack remains independent. */
public final class RouteLab {
    private static GraphHopper open(String location, String input) {
        Profile car = new Profile("car")
            .setCustomModel(GHUtility.loadCustomModelFromJar("car.json"))
            .setTurnCostsConfig(TurnCostsConfig.car());
        GraphHopperConfig config = new GraphHopperConfig()
            .putObject("graph.location", location)
            .putObject("graph.dataaccess.default_type", input == null ? "MMAP_RO" : "RAM_STORE")
            .putObject("graph.encoded_values", "car_access,car_average_speed,road_class,road_access,road_environment,roundabout")
            .putObject("import.osm.ignored_highways", "footway,cycleway,path,pedestrian,steps,bridleway,corridor,platform,construction")
            .setProfiles(List.of(car))
            .setLMProfiles(List.of(new LMProfile("car")));
        if (input != null) config.putObject("datareader.file", input);
        GraphHopper hopper = new GraphHopper().init(config);
        if (input != null) return hopper.importOrLoad();
        if (!hopper.setAllowWrites(false).load()) throw new IllegalStateException("OSM graph not found");
        return hopper;
    }

    private static void place(PrintStream out, String name, int kind, double lat, double lon) {
        if (name == null || name.isBlank() || name.length() > 160) return;
        out.println(kind + "\t" + lat + "\t" + lon + "\t" +
            name.replace('\n', ' ').replace('\r', ' ').replace('\t', ' '));
    }

    private static void index(GraphHopper hopper, String input, Path output) throws Exception {
        try (PrintStream out = new PrintStream(new java.io.BufferedOutputStream(Files.newOutputStream(output)),
                false, StandardCharsets.UTF_8);
             OSMInputFile osm = new OSMInputFile(new File(input)).setWorkerThreads(2)
                .setSkipOptions(new SkipOptions(false, true, true)).open()) {
            ReaderElement element;
            while ((element = osm.getNext()) != null) {
                if (!(element instanceof ReaderNode node) || !node.hasTags()) continue;
                int kind;
                if (node.hasTag("place", "city", "town")) kind = 0;
                else if (node.hasTag("place", "village", "suburb", "hamlet", "quarter")) kind = 1;
                else if (node.hasTag("railway", "station") || node.hasTag("aeroway", "aerodrome")) kind = 2;
                else continue;
                place(out, node.getTag("name"), kind, node.getLat(), node.getLon());
            }
            // Road suggestions are points on the imported graph. They carry
            // no address or house-number precision.
            var nodes = hopper.getBaseGraph().getNodeAccess();
            var edges = hopper.getBaseGraph().getAllEdges();
            while (edges.next()) {
                int node = edges.getBaseNode();
                place(out, edges.getName(), 3, nodes.getLat(node), nodes.getLon(node));
            }
            if (out.checkError()) throw new IOException("Cannot write OSM place index");
        }
    }

    private static Object route(GraphHopper hopper, double[] coords) {
        if (coords.length != 4) return Map.of("error", "coordinates");
        GHRequest request = new GHRequest(coords[0], coords[1], coords[2], coords[3])
            .setProfile("car").setLocale(Locale.ITALIAN);
        GHResponse response = hopper.route(request);
        if (response.hasErrors()) return Map.of("error", "no_route");
        ResponsePath best = response.getBest();
        PointList shape = best.getPoints();
        if (shape.size() < 2 || best.getDistance() < 10) return Map.of("error", "too_close");
        // Reject points far from the actual extract, in particular on islands.
        for (int i = 0; i < 2; i++) {
            int p = i == 0 ? 0 : shape.size() - 1;
            if (Math.abs(shape.getLat(p) - coords[2*i]) > 0.016 ||
                    Math.abs(shape.getLon(p) - coords[2*i+1]) > 0.02)
                return Map.of("error", "off_network");
        }
        List<double[]> points = new ArrayList<>();
        for (int i = 0; i < shape.size(); ++i)
            points.add(new double[]{shape.getLat(i), shape.getLon(i)});
        Translation it = hopper.getTranslationMap().getWithFallBack(Locale.ITALIAN);
        List<Object> steps = new ArrayList<>();
        int first = 0;
        for (Instruction step : best.getInstructions()) {
            Map<String, Object> direction = new HashMap<>(Map.of("point", first, "metres", Math.round(step.getDistance()),
                "seconds", Math.round(step.getTime() / 1000.0), "turn", step.getSign(),
                "text", step.getTurnDescription(it)));
            if (step instanceof RoundaboutInstruction circle && circle.isExited()) {
                double angle = circle.getTurnAngle();
                direction.put("exit", circle.getExitNumber());
                // Italian roundabouts are counterclockwise. Convert angle traveled
                // to the clockwise direction of the exit relative to straight on.
                if (Double.isFinite(angle) && angle < 0)
                    direction.put("heading", Math.floorMod(180 + Math.round(Math.toDegrees(angle)), 360));
            }
            steps.add(direction);
            first += step.getLength();
        }
        return Map.of("metres", Math.round(best.getDistance()),
            "seconds", Math.round(best.getTime() / 1000.0), "points", points, "steps", steps);
    }

    public static void main(String[] args) throws Exception {
        if (args.length != 1 && args.length != 2) throw new IllegalArgumentException("Expected graph [input.osm.pbf]");
        PrintStream output = System.out;
        System.setOut(System.err);
        GraphHopper hopper = open(args[0], args.length == 2 ? args[1] : null);
        try {
            if (args.length == 2) {
                index(hopper, args[1], Path.of(args[0], "places.tsv"));
                return;
            }
            BufferedReader reader = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
            ObjectMapper mapper = new ObjectMapper();
            String line;
            if ((line = reader.readLine()) != null) {
                try {
                    Object result = route(hopper, mapper.readValue(line, double[].class));
                    output.println(mapper.writeValueAsString(result));
                } catch (RuntimeException error) {
                    output.println("{\"error\":\"routing\"}");
                }
            }
        } finally {
            hopper.close();
        }
    }
}
