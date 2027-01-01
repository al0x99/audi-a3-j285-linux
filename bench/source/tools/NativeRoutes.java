import de.esolutions.fw.rudi.core.IRequest;
import de.esolutions.fw.rudi.core.IResponse;
import de.esolutions.fw.rudi.core.IRudiApi;
import de.esolutions.fw.rudi.core.impl.Responses;
import de.esolutions.fw.rudi.core.path.Paths;
import de.esolutions.fw.rudi.core.payload.PayloadException;
import de.esolutions.fw.rudi.core.payload.Payloads;
import de.esolutions.fw.rudi.runtime.IRudiRuntime;
import de.esolutions.fw.rudi.runtime.registry.ServiceDef.TypeEnum;
import de.esolutions.fw.util.genericdata.FwElement;
import de.esolutions.fw.util.genericdata.FwObject;
import de.esolutions.fw.util.genericdata.FwPrimitive;
import de.esolutions.fw.util.genericdata.ObjectKey;
import io.reactivex.Observable;
import io.reactivex.disposables.CompositeDisposable;
import java.io.InputStream;
import java.net.URI;
import java.util.Map;
import java.util.Properties;
import org.osgi.framework.BundleActivator;
import org.osgi.framework.BundleContext;
import org.osgi.framework.ServiceReference;
import org.osgi.util.tracker.ServiceTracker;

/** Read-only vehicle routes and PC browser state in the isolated VM. */
public final class NativeRoutes implements BundleActivator {
    private ServiceTracker tracker;

    private static boolean browserPopup(IRequest request) {
        if (!"update".equals(request.getCommand())
                || !request.getPath().toString().matches("/(Driver|Cluster)_Display/[a-zA-Z0-9_]{1,140}")
                || !request.getBody().isPresent() || request.getBody().get().getData().length > 96) return false;
        try {
            FwElement body = Payloads.toGeneric(request.getBody());
            if (body == null || !body.isObject() || body.asObject().keySet().size() != 1) return false;
            FwElement value = body.asObject().get(body.asObject().has("requested") ? "requested" : "visible");
            return value != null && value.isPrimitive() && value.asPrimitive().isBoolean();
        } catch (PayloadException malformed) {
            return false;
        }
    }

    private static boolean matches(FwElement value, String pattern) {
        return value != null && value.isPrimitive() && value.asPrimitive().isString()
            && value.asPrimitive().asString().matches(pattern);
    }

    private static boolean coordinate(FwElement value, int min, int max) {
        if (value == null || !value.isPrimitive() || !value.asPrimitive().isNumber()) return false;
        double n = value.asPrimitive().asNumber().value.doubleValue();
        return n >= min && n <= max && n == (int) n;
    }

    private static boolean regions(FwElement list, boolean haptic) {
        if (list == null || !list.isArray() || list.asArray().size() > 256) return false;
        for (FwElement entry : list.asArray()) {
            if (!entry.isObject()) return false;
            FwObject region = entry.asObject();
            if (!region.has("bounds") || !region.get("bounds").isObject()) return false;
            FwObject bounds = region.get("bounds").asObject();
            if (bounds.keySet().size() != 3 || !coordinate(bounds.get("width"), 0, 4096)
                    || !coordinate(bounds.get("height"), 0, 4096) || !bounds.has("pointMin")
                    || !bounds.get("pointMin").isObject()) return false;
            FwObject point = bounds.get("pointMin").asObject();
            if (point.keySet().size() != 2 || !coordinate(point.get("x"), -4096, 4096)
                    || !coordinate(point.get("y"), -4096, 4096)) return false;
            for (ObjectKey key : region.keySet()) {
                if ("bounds".equals(key.key)) continue;
                FwElement value = region.get(key);
                if (key.key == null) return false;
                if (haptic) {
                    if ("priority".equals(key.key)) {
                        if (!coordinate(value, -1, 255)) return false;
                    } else if (!key.key.matches("hapticFeedback|hapticRegion") || !coordinate(value, 0, 255)) return false;
                } else if (key.key.matches("exclusive|keepFocus|notifyOutside|translateInput|dropEvent")) {
                    if (!value.isPrimitive() || !value.asPrimitive().isBoolean()) return false;
                } else if ("regionID".equals(key.key)) {
                    if (!coordinate(value, 0, 65535)) return false;
                } else if (!key.key.matches("translateX|translateY") || !coordinate(value, -4096, 4096)) return false;
            }
        }
        return true;
    }

    // Touch regions and UI feedback reach only the virtual input manager.
    private static boolean browserInput(IRequest request) {
        String path = request.getPath().toString();
        boolean feedback = "/Driver_Display/hapticfeedback".equals(path);
        if (!"update".equals(request.getCommand())
                || (!feedback && !"/Driver_Display/HMI_ID_BROWSER_DRIVER".equals(path))
                || !request.getBody().isPresent() || request.getBody().get().getData().length > 32768) return false;
        try {
            FwElement body = Payloads.toGeneric(request.getBody());
            if (body == null || !body.isObject()) return false;
            FwObject data = body.asObject();
            if (feedback) return data.keySet().size() == 1 && coordinate(data.get("hapticFeedback"), 0, 11);
            if (data.keySet().size() != 2
                    || !matches(data.get("subComponent"), "#/main#[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}#[0-9]{13}"))
                return false;
            FwElement layers = data.get("infoForAllLayers");
            if (layers == null || !layers.isArray() || layers.asArray().size() > 32) return false;
            for (FwElement entry : layers.asArray()) {
                if (!entry.isObject()) return false;
                FwObject layer = entry.asObject();
                boolean input = layer.has("inputRegions"), haptic = layer.has("hapticRegions");
                if (!matches(layer.get("layer"), "Layer_(Browser|Popup_[A-Za-z0-9_]{1,90})")
                        || (!input && !haptic) || layer.keySet().size() != 1 + (input ? 1 : 0) + (haptic ? 1 : 0)
                        || (input && !regions(layer.get("inputRegions"), false))
                        || (haptic && !regions(layer.get("hapticRegions"), true))) return false;
            }
            return true;
        } catch (PayloadException malformed) {
            return false;
        }
    }

    private static boolean locale(FwElement value) {
        return matches(value, "[a-z]{2}_[A-Z]{2}");
    }

    // In the PC lab native_bl supplies the general object, but no RSC sends
    // driver side. Preserve any supplied value and mark the simulated field.
    private static IResponse withBenchSteering(IResponse response) {
        if (response.getStatusCode() != 200 || !response.getBody().isPresent()) return response;
        try {
            FwElement body = Payloads.toGeneric(response.getBody());
            if (body == null || !body.isObject() || !body.asObject().has("data")) return response;
            FwElement rows = body.asObject().get("data");
            if (!rows.isArray()) return response;
            for (FwElement row : rows.asArray()) {
                if (!row.isObject() || row.asObject().has("steering")
                        || !matches(row.asObject().get("name"), "general")) continue;
                row.asObject().add("steering", new FwPrimitive("leftHandDrive"));
                FwObject headers = new FwObject();
                for (Map.Entry<String, FwElement> header : response.getHeaders()) {
                    headers.add(header.getKey(), header.getValue());
                }
                headers.add("X-MMI-Source", new FwPrimitive("P3853+bench-leftHandDrive"));
                return Responses.from(200, Payloads.fromGeneric(body, Payloads.getMimeType(response.getBody())), headers);
            }
        } catch (PayloadException unsupported) {
            return response;
        }
        return response;
    }

    private static boolean browserLanguages(IRequest request) {
        String path = request.getPath().toString();
        boolean change = "insert".equals(request.getCommand()) && "/changeRequests".equals(path);
        boolean component = "update".equals(request.getCommand())
            && "/components/550807a5-a7d5-3173-b1ca-9b2fd16814e5".equals(path);
        if ((!change && !component) || !request.getBody().isPresent()
                || request.getBody().get().getData().length > 4096) return false;
        try {
            FwElement body = Payloads.toGeneric(request.getBody());
            if (body == null || !body.isObject()) return false;
            FwObject data = body.asObject();
            if (change) {
                return data.keySet().size() == 3 && matches(data.get("componentType"), "graphicalUserInterface")
                    && locale(data.get("newLanguage")) && matches(data.get("newVoice"), "default");
            }
            if (data.keySet().size() == 2 && data.has("state") && data.has("currentLanguage")) {
                return locale(data.get("currentLanguage")) && matches(data.get("state"), "successfull");
            }
            if (data.keySet().size() != 1 || !data.has("availableLanguages")) return false;
            FwElement languages = data.get("availableLanguages");
            if (!languages.isArray() || languages.asArray().size() < 1 || languages.asArray().size() > 64) return false;
            for (FwElement entry : languages.asArray()) {
                if (!entry.isObject() || entry.asObject().keySet().size() != 1
                        || !entry.asObject().has("language") || !locale(entry.asObject().get("language"))) return false;
            }
            return true;
        } catch (PayloadException malformed) {
            return false;
        }
    }

    private static void connect(CompositeDisposable links, IRudiRuntime runtime,
                                String path, String locator) {
        links.add(runtime.resolveService(URI.create(locator + path))
            .switchMap(proxy -> {
                // A disconnection cancels the previous registration, including its WS adapter.
                if (!proxy.isPresent()) return Observable.empty();
                IRudiApi adapter = request -> {
                    boolean allowed = "retrieve".equals(request.getCommand())
                        || ("/language".equals(path) && "comm://323:1".equals(locator) && browserLanguages(request))
                        || ("/mcppopupmanager".equals(path) && "comm://397:1".equals(locator) && browserPopup(request))
                        || ("/mcpinputmanager".equals(path) && "comm://395:1".equals(locator) && browserInput(request));
                    if (!allowed) return Observable.just(Responses.from(405));
                    Observable<IResponse> replies = proxy.get().actionRequest(request);
                    if ("/vehicleinformation".equals(path) && "comm://399:31".equals(locator)
                            && "/vehicleData".equals(request.getPath().toString()))
                        return replies.map(NativeRoutes::withBenchSteering);
                    return replies;
                };
                TypeEnum type = "/mcpdisplaymanager".equals(path) || "/mcppopupmanager".equals(path)
                    || "/mcpinputmanager".equals(path) ? TypeEnum.RSI : TypeEnum.VIWI;
                return runtime.registerService(Paths.from(path), adapter, type,
                    new FwObject());
            }).subscribe(service -> System.err.println("Native route available " + path),
                error -> System.err.println("Native route failed " + path + " " + error.getClass().getName())));
    }

    public void start(BundleContext context) throws Exception {
        Properties routes = new Properties();
        try (InputStream stream = NativeRoutes.class.getResourceAsStream("/native-routes.properties")) {
            routes.load(stream);
        }
        tracker = new ServiceTracker(context, IRudiRuntime.class.getName(), null) {
            public Object addingService(ServiceReference ref) {
                IRudiRuntime runtime = (IRudiRuntime) context.getService(ref);
                if (runtime == null) return null;
                CompositeDisposable links = new CompositeDisposable();
                for (String path : routes.stringPropertyNames()) {
                    connect(links, runtime, path, routes.getProperty(path));
                }
                return links;
            }

            public void removedService(ServiceReference ref, Object links) {
                ((CompositeDisposable) links).dispose();
                context.ungetService(ref);
            }
        };
        tracker.open();
    }

    public void stop(BundleContext context) {
        tracker.close();
    }
}
