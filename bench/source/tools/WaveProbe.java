import de.eso.mw.Launcher;
import de.esolutions.fw.comm.agent.Agent;
import de.esolutions.fw.comm.dsi.waveplayer.DSIWavePlayerReply;
import de.esolutions.fw.comm.dsi.waveplayer.impl.DSIWavePlayerProxy;
import de.esolutions.fw.comm.dsi.radio.DSIUnifiedTunerReply;
import de.esolutions.fw.comm.dsi.radio.impl.DSIUnifiedTunerProxy;
import java.io.File;
import java.lang.reflect.Proxy;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.dsi.ifc.waveplayer.Constants;

/** One local playback request in the disposable HMI JVM. */
public final class WaveProbe implements DSIWavePlayerReply {
    private final int tone;
    private final CountDownLatch ringerReset = new CountDownLatch(1);
    private final CountDownLatch finished = new CountDownLatch(1);
    private volatile boolean playing;
    private volatile int error;

    private WaveProbe(int tone) {
        this.tone = tone;
    }

    public void updateStatus(int state, int id, int subStatus, int valid) {
        // The HMI stops ringtones 1..10 during startup. The longest recording
        // crosses that boundary, so start it only after the final stop.
        if (state == Constants.STATE_IDLE && id == Constants.TONEID_RINGTONE_10
                && valid == 1 && subStatus == Constants.SUBSTATE_OK) {
            ringerReset.countDown();
        }
        // Ignore the initial subscription snapshot, including idle for tone zero.
        if (id != tone || valid != 1) return;
        if (subStatus != Constants.SUBSTATE_OK) {
            error = subStatus;
            finished.countDown();
        } else if (state == Constants.STATE_PLAYONCE) {
            playing = true;
        } else if (playing && state == Constants.STATE_IDLE) {
            finished.countDown();
        }
    }

    public void asyncException(int id, String message, int code) {
        error = Constants.SUBSTATE_ERROR_INTERNAL;
        finished.countDown();
    }

    public void yyIndication(String name, String argument) {}

    private static void observeRadio() {
        CountDownLatch update = new CountDownLatch(1);
        DSIUnifiedTunerReply reply = (DSIUnifiedTunerReply) Proxy.newProxyInstance(
                WaveProbe.class.getClassLoader(), new Class<?>[]{DSIUnifiedTunerReply.class},
                (proxy, method, args) -> {
                    if (method.getDeclaringClass() == Object.class) {
                        if ("hashCode".equals(method.getName())) return System.identityHashCode(proxy);
                        if ("equals".equals(method.getName())) return proxy == args[0];
                        return "RadioProbe";
                    }
                    if (method.getName().startsWith("update")) update.countDown();
                    return null;
                });
        DSIUnifiedTunerProxy tuner = new DSIUnifiedTunerProxy(0, reply);
        try {
            tuner.getProxy().connectAsync();
            if (!tuner.getProxy().getLifecycle().waitUntilAlive(15000)) {
                System.err.println("RadioProbe TIMEOUT");
                return;
            }
            tuner.setNotification();
            System.err.println(update.await(5, TimeUnit.SECONDS)
                    ? "RadioProbe CONNECTED_UPDATE" : "RadioProbe CONNECTED_NO_UPDATE");
        } catch (Exception ex) {
            System.err.println("RadioProbe FAILED");
        } finally {
            tuner.getProxy().disconnectAsync();
        }
    }

    private void play() throws Exception {
        // The guest init bounds startup even if the HMI never publishes its agent.
        while (Agent.getAgent() == null) Thread.sleep(100);
        if (!Agent.getAgent().waitUntilAlive()) return;
        if ("1".equals(System.getenv("mmi_radio_probe"))) {
            new Thread(WaveProbe::observeRadio, "RadioProbe").start();
        }
        String station = System.getenv("mmi_lab_station");
        if (station != null) RadioLab.select(Integer.parseInt(station));
        DSIWavePlayerProxy client = new DSIWavePlayerProxy(0, this);
        client.getProxy().connectAsync();
        if (!client.getProxy().getLifecycle().waitUntilAlive(10000)) return;
        try {
            client.setNotification();
            if (tone == Constants.TONEID_RINGTONE_7 && !ringerReset.await(18, TimeUnit.SECONDS)) {
                System.err.println("WaveProbe did not observe the HMI ringer reset");
                return;
            }
            client.requestStatus(Constants.STATE_PLAYONCE, tone);
            // The longest P3853 ringtone lasts just under 16 seconds.
            if (finished.await(20, TimeUnit.SECONDS) && playing && error == 0) {
                new File("/tmp/tone.done").createNewFile();
            } else {
                System.err.println("WaveProbe error " + error);
            }
        } finally {
            client.getProxy().disconnectAsync();
        }
    }

    public static void main(String[] args) {
        int tone = Integer.parseInt(System.getenv("mmi_tone"));
        if (!(tone >= Constants.TONEID_RINGTONE_1 && tone <= Constants.TONEID_RINGTONE_10)
                && tone != Constants.TONEID_STREETVIEW && tone != Constants.TONEID_SMS_MAIL
                && tone != Constants.TONEID_BEEP && tone != Constants.TONEID_WARNING_2
                && tone != Constants.TONEID_NAVPOI && tone != Constants.TONEID_WELCOME
                && tone != Constants.TONEID_LEAVING) {
            throw new IllegalArgumentException("Invalid lab tone");
        }
        new Thread(() -> {
            try {
                new WaveProbe(tone).play();
            } catch (Exception ex) {
                System.err.println("WaveProbe failed " + ex.getClass().getSimpleName());
            }
        }, "WaveProbe").start();
        Launcher.main(args);
    }
}
