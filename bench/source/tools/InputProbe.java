import de.eso.mw.Launcher;
import de.eso.mw.commons.region.CountryAndRegionCoding;
import de.esolutions.fw.comm.agent.Agent;
import de.esolutions.fw.comm.dsi.input.DSITextInputReply;
import de.esolutions.fw.comm.dsi.input.impl.DSITextInputProxy;
import java.io.File;
import java.util.Arrays;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.dsi.ifc.input.Candidate;
import org.dsi.ifc.input.Constants;
import org.dsi.ifc.input.Coordinate;
import org.dsi.ifc.input.HMIContext;

/** Exercise the original Italian dictionary and handwriting engine in a disposable JVM. */
public final class InputProbe implements DSITextInputReply {
    private final CountDownLatch context = new CountDownLatch(1);
    private final CountDownLatch handwriting = new CountDownLatch(1);
    private final CountDownLatch text = new CountDownLatch(1);
    private final CountDownLatch prediction = new CountDownLatch(1);
    private final CountDownLatch cleared = new CountDownLatch(1);
    private final CountDownLatch recognized = new CountDownLatch(1);

    public void setActiveHMIContextResult(int mode, int[] modes, int sequence, int valid) {
        if (sequence == 101 && valid == 1 && modes != null
                && Arrays.stream(modes).anyMatch(m -> m == Constants.INPUTUNITTYPE_HWR)) context.countDown();
    }

    public void setInputUnitTypeResult(int mode, int[] modes, int sequence, int valid) {
        if (sequence == 102 && valid == 1 && mode == Constants.INPUTUNITTYPE_HWR) handwriting.countDown();
    }

    public void setTextResult(Candidate[] results, int sequence, int position, int valid) {
        if (valid == 1 && sequence == 103) text.countDown();
        if (valid == 1 && sequence == 105) cleared.countDown();
    }

    public void predictionResults(Candidate[] results, int sequence, int valid) {
        if (sequence == 104 && valid == 1 && results != null
                && Arrays.stream(results).anyMatch(item -> "buongiorno".equals(item.candidate))) {
            prediction.countDown();
        }
    }

    public void updateRecognizedResult(Candidate[] results, int source, int sequence, int valid) {
        if (sequence == 106 && valid == 1 && source == Constants.SOURCE_HWR
                && results != null && results.length > 0 && "1".equals(results[0].candidate)) {
            recognized.countDown();
        }
    }

    public void setTouchCoordinatesResult(int sequence, int valid) {}
    public void conversionResults(Candidate[] results, int sequence, int valid) {}
    public void setKeyboardLayoutResult(int mode, int[] modes, int sequence, int valid) {}
    public void setCapitalizationModeResult(int sequence, int valid) {}
    public void factoryResetResult(boolean done) {}
    public void profileResetResult(String profile, boolean done, int valid) {}
    public void addToDictionaryResult(boolean done, int valid) {}
    public void setProfileIDResult(String profile, boolean done, int valid) {}
    public void setDeviceIDResult(int[] ids, boolean done, int valid) {}
    public void addTransliterationToDictionaryResult(boolean done, int valid) {}
    public void beginSubsetResult(boolean done, int valid) {}
    public void endSubsetResult(boolean done, int valid) {}
    public void userDictionaryContainsResult(String word, boolean found, int valid) {}
    public void asyncException(int id, String message, int code) {}
    public void indicateErrorStatus(int status, String message) {}
    public void yyIndication(String name, String argument) {}

    private static void require(CountDownLatch latch, String stage) throws Exception {
        if (!latch.await(5, TimeUnit.SECONDS)) throw new IllegalStateException(stage);
    }

    private void run() throws Exception {
        while (Agent.getAgent() == null) Thread.sleep(100);
        if (!Agent.getAgent().waitUntilAlive()) return;
        DSITextInputProxy client = new DSITextInputProxy(0, this);
        client.getProxy().connectAsync();
        if (!client.getProxy().getLifecycle().waitUntilAlive(11000)) return;
        try {
            client.setNotification();
            // The product uses context 9 for free text in a message template.
            CountryAndRegionCoding eu = CountryAndRegionCoding.EU;
            client.setActiveHMIContext(new HMIContext(9, "it_IT", eu.region(), eu.countryCoding(), "AU", false), 101);
            require(context, "context");
            client.setInputUnitType(Constants.INPUTUNITTYPE_HWR, 102);
            require(handwriting, "handwriting");
            client.setText("buong", 103);
            require(text, "text");
            client.getPrediction("buong", 6, 104);
            require(prediction, "prediction");
            System.out.println("DSITextInput it_IT prediction: buong -> buongiorno");
            client.setText("", 105);
            require(cleared, "clear");
            // Draw a short rising stroke followed by a vertical downstroke.
            Coordinate[] points = new Coordinate[25];
            for (int i = 0; i < points.length; i++) {
                int gesture = i == 0 ? Constants.INPUTGESTURETYPE_DOWN
                        : i == points.length - 1 ? Constants.INPUTGESTURETYPE_UP : Constants.INPUTGESTURETYPE_MOVE;
                points[i] = new Coordinate(90 + Math.min(i, 5) * 10, 50 + Math.abs(i - 5) * 10, 100 + i * 14, gesture);
            }
            client.setTouchCoordinates(points, 106);
            require(recognized, "recognition");
            System.out.println("DSITextInput it_IT handwriting: 25 points -> 1");
            new File("/tmp/input.done").createNewFile();
        } finally {
            client.getProxy().disconnectAsync();
        }
    }

    public static void main(String[] args) {
        new Thread(() -> {
            try {
                new InputProbe().run();
            } catch (Exception ex) {
                System.err.println("InputProbe failed: " + ex.getClass().getSimpleName() + " " + ex.getMessage());
            }
        }, "InputProbe").start();
        Launcher.main(args);
    }
}
