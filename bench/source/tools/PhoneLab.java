import de.dreisoft.lsd.BundleRegistry;
import de.eso.mw.bluetooth.bl.devices.BluetoothDevice;
import de.eso.mw.bluetooth.bl.devices.BluetoothDeviceProvider;
import de.eso.mw.connectivity.api.lookup.DeviceLookup;
import de.eso.rsi.connectivity.ConnectivityDeviceObject;
import de.esolutions.fw.comm.agent.Agent;
import de.esolutions.fw.comm.dsi.addressbook.DSIAdbReply;
import de.esolutions.fw.comm.dsi.addressbook.DSIAdbS;
import de.esolutions.fw.comm.dsi.addressbook.impl.DSIAdbService;
import de.esolutions.fw.comm.dsi.audio.DSISoundReply;
import de.esolutions.fw.comm.dsi.audio.DSISoundS;
import de.esolutions.fw.comm.dsi.audio.impl.DSISoundService;
import de.esolutions.fw.comm.dsi.messaging.DSIMessagingReply;
import de.esolutions.fw.comm.dsi.messaging.DSIMessagingS;
import de.esolutions.fw.comm.dsi.messaging.impl.DSIMessagingService;
import de.esolutions.fw.comm.dsi.telephoneng.DSIBluetoothHeadsetReply;
import de.esolutions.fw.comm.dsi.telephoneng.DSIBluetoothHeadsetS;
import de.esolutions.fw.comm.dsi.telephoneng.impl.DSIBluetoothHeadsetService;
import de.esolutions.fw.comm.dsi.waveplayer.DSIWavePlayerReply;
import de.esolutions.fw.comm.dsi.waveplayer.DSIWavePlayerS;
import de.esolutions.fw.comm.dsi.waveplayer.impl.DSIWavePlayerService;
import io.reactivex.Observable;
import java.util.Collections;
import java.util.Hashtable;
import java.util.List;
import java.util.Map;
import org.dsi.ifc.addressbook.ProfileInfo;
import org.dsi.ifc.messaging.MessagingAccount;
import org.dsi.ifc.waveplayer.Constants;
import org.osgi.framework.BundleActivator;
import org.osgi.framework.BundleContext;

/** Disconnected peripherals for the media VM. The P3853 still owns the phone resources. */
public final class PhoneLab implements BundleActivator {
    private static <T> void publish(BundleContext context, Class<T> api, T service) {
        if (context.getServiceReference(api.getName()) != null) return;
        Hashtable<String, String> properties = new Hashtable<>();
        properties.put("apiType", "PUBLIC");
        properties.put("$app", "PC");
        properties.put("$bundle", "bench");
        context.registerService(api.getName(), service, properties);
    }

    public void start(BundleContext context) {
        MediaLab.registerBrowser(context);
        publish(context, BluetoothDeviceProvider.class, new BluetoothDeviceProvider() {
            public Observable<List<BluetoothDevice>> devices() {
                return Observable.just(Collections.emptyList());
            }
            public Observable<BluetoothDevice> device(String id) { return Observable.empty(); }
        });
        publish(context, DeviceLookup.class, new DeviceLookup() {
            public Observable<Map<String, ConnectivityDeviceObject>> macAddressToConnectivityDeviceMap() {
                return Observable.just(Collections.emptyMap());
            }
            public Observable<Map<String, ConnectivityDeviceObject>> nameToConnectivityDeviceMap() {
                return Observable.just(Collections.emptyMap());
            }
        });
    }

    public void stop(BundleContext context) {}

    static void register(Agent agent) throws Exception {
        agent.registerService(new DSIAdbService(0, MediaLab.provide(DSIAdbS.class, (name, args) -> {
            if ("setNotification".equals(name)) {
                DSIAdbReply reply = (DSIAdbReply) args[args.length - 1];
                reply.updateAdbState(org.dsi.ifc.addressbook.Constants.ADBSTATE_READY, MediaLab.INITIAL);
                reply.updateProfileInfo(new ProfileInfo[0], MediaLab.INITIAL);
                reply.updateDeviceConnected(false, 0, MediaLab.INITIAL);
            }
        })));
        agent.registerService(new DSIBluetoothHeadsetService(0, MediaLab.provide(DSIBluetoothHeadsetS.class, (name, args) -> {
            if ("setNotification".equals(name)) {
                DSIBluetoothHeadsetReply reply = (DSIBluetoothHeadsetReply) args[args.length - 1];
                reply.updateScoConnected(false, MediaLab.INITIAL);
                reply.updateWidebandSpeech(false, MediaLab.INITIAL);
            }
        })));
        agent.registerService(new DSIMessagingService(0, MediaLab.provide(DSIMessagingS.class, (name, args) -> {
            if ("setNotification".equals(name)) {
                DSIMessagingReply reply = (DSIMessagingReply) args[args.length - 1];
                reply.updateSynchInProgress(false, MediaLab.INITIAL);
                reply.updateMessagingAccounts(new MessagingAccount[0], MediaLab.INITIAL);
            }
        })));
        agent.registerService(new DSIWavePlayerService(0, MediaLab.provide(DSIWavePlayerS.class, (name, args) -> {
            if ("setNotification".equals(name)) {
                DSIWavePlayerReply reply = (DSIWavePlayerReply) args[args.length - 1];
                reply.updateStatus(0, Constants.STATE_IDLE, Constants.SUBSTATE_OK, MediaLab.INITIAL);
            }
        })));
        agent.registerService(new DSISoundService(0, MediaLab.provide(DSISoundS.class, (name, args) -> {
            DSISoundReply reply = (DSISoundReply) args[args.length - 1];
            switch (name) {
                case "setNotification": reply.updateVolumeRange(0, 40, MediaLab.INITIAL); break;
                case "getVolumeRange": reply.updateVolumeRange(0, 40, 1); break;
                case "getMenuVolEntRange": reply.menuVolEntRange((int) args[0], 0, 40); break;
                case "getFader": reply.updateFader((int) args[0], (int) args[1], (short) 0, 1); break;
                case "getLoweringEntertainment":
                    reply.updateLoweringEntertainment((int) args[0], (int) args[1], (int) args[2], (short) 0, 1);
                    break;
            }
        })));
        BundleRegistry.getInstance().installBundle("bench", PhoneLab.class).start();
    }
}
