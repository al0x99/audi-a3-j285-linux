import de.esolutions.fw.comm.agent.Agent;
import de.esolutions.fw.comm.dsi.radio.DSIUnifiedTunerReply;
import de.esolutions.fw.comm.dsi.radio.DSIUnifiedTunerS;
import de.esolutions.fw.comm.dsi.radio.impl.DSIUnifiedTunerProxy;
import de.esolutions.fw.comm.dsi.radio.impl.DSIUnifiedTunerService;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.lang.reflect.Proxy;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import org.dsi.ifc.radio.UnifiedStation;
import org.dsi.ifc.radio.WavebandInfo;
import static org.dsi.ifc.radio.DSIUnifiedTuner.*;

/** Synthetic stations for a disposable PC guest without a physical receiver. */
public final class RadioLab {
    private static UnifiedStation station(int number) {
        UnifiedStation s = new UnifiedStation();
        s.shortName = "Rai " + number;
        s.longName = "Rai Radio " + number;
        s.frequency = 90000 + 1000 * number;
        s.piSId = 0x5100 + number;
        s.rds = true;
        s.ptyCodes = new byte[0];
        return s;
    }

    public static void main(String[] args) {
        new Thread(() -> {
            try {
                while (Agent.getAgent() == null) Thread.sleep(100);
                if (Agent.getAgent().waitUntilAlive()) register(Agent.getAgent(), true);
            } catch (Exception ex) {
                System.err.println("RadioLab registrationFailed");
            }
        }, "RadioLab").start();
        de.eso.mw.Launcher.main(args);
    }

    private static void publish(DSIUnifiedTunerReply reply, UnifiedStation[] stations, boolean menu)
            throws de.esolutions.fw.comm.core.method.MethodException {
        // The Audi dispatcher confirms a new listener on bit 7 and strips it before delivery.
        int valid = menu ? 0x81 : 1;
        reply.updateDetectedDevice(DEVICETYPE_RU, valid);
        reply.updateWavebandInfoList(new WavebandInfo[]{new WavebandInfo(WAVEBAND_FM, 87500, 108000, 100, 1000)}, valid);
        reply.updateDeviceUsageStatus(DEVICEUSAGE_AVAILABLE, valid);
        reply.updateAudioStatus(AUDIOSTATUS_ANALOG, valid);
        reply.updateStationList(stations, valid);
        reply.updateStationListAM(new UnifiedStation[0], valid);
        if (menu) reply.updateSelectedStation(stations[0], valid);
        System.err.println("RadioLab published");
    }

    private static DSIUnifiedTunerService register(Agent agent, boolean menu) throws Exception {
        UnifiedStation[] stations = {station(1), station(2), station(3)};
        DSIUnifiedTunerS server = (DSIUnifiedTunerS) Proxy.newProxyInstance(
            RadioLab.class.getClassLoader(), new Class<?>[]{DSIUnifiedTunerS.class},
            (proxy, method, args) -> {
                String name = method.getName();
                if (method.getDeclaringClass() == Object.class) {
                    if ("hashCode".equals(name)) return System.identityHashCode(proxy);
                    if ("equals".equals(name)) return proxy == args[0];
                    return "RadioLab";
                }

                System.err.println("RadioLab " + name);
                DSIUnifiedTunerReply reply = (DSIUnifiedTunerReply) args[args.length - 1];
                if ("setNotification".equals(name)) {
                    publish(reply, stations, menu);
                } else if ("setRegMode".equals(name)) {
                    reply.updateRegModeStatus((int) args[0], 1);
                } else if ("setListMode".equals(name)) {
                    reply.listMode((int) args[0]);
                } else if ("setSoftLinkSwitch".equals(name)) {
                    reply.updateSoftLinkSwitchStatus((int) args[0], 1);
                } else if ("switchDeviceUsage".equals(name)) {
                    reply.updateDeviceUsageStatus((int) args[0], 1);
                } else if ("selectStation".equals(name)) {
                    for (UnifiedStation station : stations) {
                        if (station.frequency == (int) args[0] && station.piSId == (int) args[1]) {
                            reply.selectStationStatus(SELECTSTATIONSTATUS_RUNNING);
                            reply.updateSelectedStation(station, 1);
                            reply.selectStationStatus(SELECTSTATIONSTATUS_DONE);
                            return null;
                        }
                    }
                    reply.selectStationStatus(SELECTSTATIONSTATUS_FAILURE);
                }
                return null;
            });
        DSIUnifiedTunerService service = new DSIUnifiedTunerService(0, server);
        agent.registerService(service);
        return service;
    }

    static void select(int number) throws Exception {
        Agent agent = Agent.getAgent();
        DSIUnifiedTunerService service = register(agent, false);
        CompletableFuture<UnifiedStation[]> list = new CompletableFuture<>();
        ArrayBlockingQueue<UnifiedStation> selected = new ArrayBlockingQueue<>(1);
        ArrayBlockingQueue<Integer> status = new ArrayBlockingQueue<>(1);
        DSIUnifiedTunerReply listener = (DSIUnifiedTunerReply) Proxy.newProxyInstance(
            RadioLab.class.getClassLoader(), new Class<?>[]{DSIUnifiedTunerReply.class},
            (proxy, method, args) -> {
                switch (method.getName()) {
                    case "equals": return proxy == args[0];
                    case "hashCode": return System.identityHashCode(proxy);
                    case "toString": return "RadioLabListener";
                    case "updateStationList":
                        if ((int) args[1] == 1) list.complete((UnifiedStation[]) args[0]);
                        break;
                    case "updateSelectedStation":
                        if ((int) args[1] == 1) selected.offer((UnifiedStation) args[0]);
                        break;
                    case "selectStationStatus":
                        if ((int) args[0] != SELECTSTATIONSTATUS_RUNNING) status.offer((int) args[0]);
                        break;
                }
                return null;
            });
        DSIUnifiedTunerProxy client = new DSIUnifiedTunerProxy(0, listener);
        try {
            client.getProxy().connectAsync();
            if (!client.getProxy().getLifecycle().waitUntilAlive(8000)) throw new IllegalStateException();
            client.setNotification();
            UnifiedStation[] received = list.get(4, TimeUnit.SECONDS);
            if (received.length != 3) throw new IllegalStateException();
            for (int i = 0; i < received.length; i++) {
                if (!station(i + 1).longName.equals(received[i].longName)) throw new IllegalStateException();
            }
            if (number != 0) {
                tune(client, selected, status, received[number - 1]);
                return;
            }
            BufferedReader commands = new BufferedReader(new InputStreamReader(System.in, "US-ASCII"));
            System.err.println("RadioLab ready");
            String line;
            while ((line = commands.readLine()) != null) {
                if (line.matches("[123]")) tune(client, selected, status, received[Integer.parseInt(line) - 1]);
            }
        } finally {
            client.getProxy().disconnectAsync();
            agent.unregisterService(service);
        }
    }

    private static void tune(DSIUnifiedTunerProxy client, ArrayBlockingQueue<UnifiedStation> selected,
                             ArrayBlockingQueue<Integer> status, UnifiedStation target) throws Exception {
        client.selectStation(target.frequency, target.piSId, 0, 0, 0, false, 0, ONLINEAVAILABILITY_AVAILABLE);
        UnifiedStation actual = selected.poll(4, TimeUnit.SECONDS);
        Integer result = status.poll(4, TimeUnit.SECONDS);
        if (actual == null || result == null || result != SELECTSTATIONSTATUS_DONE
                || !target.longName.equals(actual.longName) || actual.frequency != target.frequency
                || actual.piSId != target.piSId) throw new IllegalStateException("DSI tuning failed");
        System.err.println("RadioLab selected " + (actual.piSId - 0x5100));
    }
}
