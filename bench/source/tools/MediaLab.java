import de.eso.mw.media.bl.search.MediaTrufflesSearchAdapter;
import de.eso.mw.media.bl.search.SearchAnswer;
import de.esolutions.fw.comm.agent.Agent;
import de.esolutions.fw.comm.core.method.MethodException;
import de.esolutions.fw.comm.dsi.audio.DSIAudioManagementReply;
import de.esolutions.fw.comm.dsi.audio.DSIAudioManagementS;
import de.esolutions.fw.comm.dsi.audio.impl.DSIAudioManagementService;
import de.esolutions.fw.comm.dsi.media.DSIMediaBaseReply;
import de.esolutions.fw.comm.dsi.media.DSIMediaBaseS;
import de.esolutions.fw.comm.dsi.media.DSIMediaBrowserReply;
import de.esolutions.fw.comm.dsi.media.DSIMediaBrowserS;
import de.esolutions.fw.comm.dsi.media.DSIMediaPlayerReply;
import de.esolutions.fw.comm.dsi.media.DSIMediaPlayerS;
import de.esolutions.fw.comm.dsi.media.impl.DSIMediaBaseService;
import de.esolutions.fw.comm.dsi.media.impl.DSIMediaBrowserService;
import de.esolutions.fw.comm.dsi.media.impl.DSIMediaPlayerService;
import de.esolutions.fw.comm.dsi.powermanagement.DSIPowerManagementReply;
import de.esolutions.fw.comm.dsi.powermanagement.DSIPowerManagementS;
import de.esolutions.fw.comm.dsi.powermanagement.impl.DSIPowerManagementService;
import io.reactivex.Observable;
import io.reactivex.Single;
import java.io.IOException;
import java.lang.reflect.Proxy;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Hashtable;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import org.dsi.ifc.media.*;
import org.dsi.ifc.powermanagement.ClampSignal;
import org.dsi.ifc.powermanagement.DSIPowerManagement;
import org.osgi.framework.BundleContext;
import static org.dsi.ifc.audio.Constants.*;
import static org.dsi.ifc.media.DSIMediaBase.*;
import static org.dsi.ifc.media.DSIMediaPlayer.*;
import static org.dsi.ifc.media.DSIMediaBrowser.CONTENTTYPE_AUDIO;

/** USB peripheral model for the private PC guest. The HMI owns source selection and routing. */
public final class MediaLab {
    private static final long DEVICE = 1, MEDIUM = 101;
    private static final Path MOUNT = Paths.get("/media/sda1");
    private static final String ALBUM = "USB 1", ARTIST = "Audi MMI";
    // Bit 7 acknowledges the initial subscription and is consumed by the dispatcher.
    static final int INITIAL = 0x81;
    // Each shuffle state supports repeat off, repeat selection and repeat file.
    private static final PlaybackMode[] MODES = {
        new PlaybackMode(1, PLAYBACKSCOPE_SELECTION, 0),
        new PlaybackMode(2, PLAYBACKSCOPE_SELECTION, PLAYMODEFLAG_REPEAT),
        new PlaybackMode(3, PLAYBACKSCOPE_FILE, PLAYMODEFLAG_REPEAT),
        new PlaybackMode(4, PLAYBACKSCOPE_SELECTION, PLAYMODEFLAG_SHUFFLE),
        new PlaybackMode(5, PLAYBACKSCOPE_SELECTION, PLAYMODEFLAG_SHUFFLE | PLAYMODEFLAG_REPEAT),
        new PlaybackMode(6, PLAYBACKSCOPE_FILE, PLAYMODEFLAG_SHUFFLE | PLAYMODEFLAG_REPEAT)
    };
    private PlaybackMode mode = MODES[1];
    private final List<Integer> order = new ArrayList<>();
    private final ListEntry[] tracks;
    private final int[] duration;
    private final Capabilities caps = new Capabilities();
    private DSIMediaPlayerReply player;
    private String language = "en_GB";
    private boolean attached, local = true;
    private int index, position, state = PLAYBACKSTATE_READY_TO_PLAY;
    private long started;
    private int anchor, rate;

    private MediaLab() throws IOException {
        List<String> rows = Files.readAllLines(MOUNT.resolve("CATALOG.TSV"));
        if (rows.isEmpty()) throw new IOException("No tracks");
        tracks = new ListEntry[rows.size()];
        duration = new int[rows.size()];
        for (int i = 0; i < rows.size(); i++) {
            String[] row = rows.get(i).split("\\t");
            if (row.length != 4 || !row[0].matches("TRACK([0-9]{2})?\\.WAV") ||
                    Files.size(MOUNT.resolve(row[0])) != Long.parseLong(row[3])) {
                throw new IOException("Invalid USB media");
            }
            duration[i] = Integer.parseInt(row[2]);
            order.add(i);
            ListEntryExt ext = new ListEntryExt();
            ext.album = ALBUM;
            ext.artist = ARTIST;
            ext.titleID = i + 1;
            tracks[i] = new ListEntry(1001L + i, row[0], row[1], CONTENTTYPE_AUDIO, duration[i] / 1000, 0, ext);
        }
        caps.play = caps.resume = caps.pause = caps.stop = true;
        caps.playTime = caps.totalPlaytime = caps.detailInfos = caps.playView = true;
        caps.browseWhilePlay = caps.skipFwd = caps.skipBwd = true;
        caps.setTimePos = caps.fastFwd = caps.fastBwd = true;
        caps.playbackModes = caps.playbackModeToggle = true;
    }

    private EntryInfo detail(int i) {
        EntryInfo e = new EntryInfo();
        e.entryID = tracks[i].entryID;
        e.filename = tracks[i].filename;
        e.title = tracks[i].title;
        e.contentType = CONTENTTYPE_AUDIO;
        e.artist = ARTIST;
        e.album = ALBUM;
        e.trackNo = i + 1;
        e.numTracks = tracks.length;
        return e;
    }

    private int locate(long id) {
        for (int i = 0; i < tracks.length; i++) if (tracks[i].entryID == id) return i;
        return -1;
    }

    private ListEntry[] page(int start, int count) {
        if (start < 0 || start >= tracks.length || count < 0) return new ListEntry[0];
        return Arrays.copyOfRange(tracks, start, start + Math.min(count, tracks.length - start));
    }

    private void base(String name, Object[] args) throws MethodException {
        DSIMediaBaseReply reply = (DSIMediaBaseReply) args[args.length - 1];
        // PlayerRouter waits for the selected language before assigning a player.
        if ("setPreferredLanguage".equals(name)) {
            language = (String) args[0];
            reply.updatePreferredLanguage(language, 1);
            return;
        }
        if (!"setNotification".equals(name)) return;
        reply.updatePreferredLanguage(language, INITIAL);
        MediaCapabilities media = new MediaCapabilities();
        media.rawBrowser = media.playbackModes = true;
        int scanned = MEDIAFLAG_PASS_ALL_COMPLETED | MEDIAFLAG_PASS_FILESYSTEM_COMPLETED | MEDIAFLAG_PASS_METADATA_COMPLETED;
        DeviceMetaInformation meta = new DeviceMetaInformation(0, 0, "PC01", "", "");
        reply.updateDeviceList(new DeviceInfo[]{new DeviceInfo(DEVICE, DEVICETYPE_USB, 1, 0)}, INITIAL);
        reply.updateMediaList(new MediaInfo[]{new MediaInfo(DEVICE, MEDIUM, MEDIATYPE_FILESYSTEM, "PC-USB-1",
                ALBUM, MOUNT.toString(), scanned, media, "", meta)}, INITIAL);
    }

    private void features(int valid) throws MethodException {
        int status = local ? DYNAMICFEATURESTATUS_ENABLED : DYNAMICFEATURESTATUS_DISABLED;
        player.updateDynamicFeaturesInfo(new DynamicFeatureInfo[]{
            new DynamicFeatureInfo(DYNAMICFEATURETYPE_LOCALPLAYBACK, status)}, valid);
    }

    private void reportPosition(int valid) throws MethodException {
        player.updatePlayPosition(tracks[index].entryID, position, duration[index], valid);
    }

    private void snapshot(int valid) throws MethodException {
        player.updateActiveMedia(attached ? DEVICE : 0L, attached ? MEDIUM : 0L, 0, PHYSICALPLAYERID_1, valid);
        player.updateCapabilities(caps, valid);
        features(valid);
        player.updatePlaybackModeList(MODES, valid);
        player.updatePlaybackMode(mode.modeID, valid);
        player.updatePlaybackState(state, valid);
        player.updatePlayViewSize(tracks.length, PLAYVIEWFLAG_NONE, valid);
        reportPosition(valid);
    }

    private void select(int next) throws MethodException {
        select(next, 0);
    }

    private void select(int next, int offset) throws MethodException {
        index = Math.floorMod(next, tracks.length);
        position = anchor = Math.max(0, Math.min(offset, duration[index]));
        started = System.nanoTime();
        reportPosition(1);
    }

    private void setMode(int requested) throws MethodException {
        int group = (mode.modeFlag & PLAYMODEFLAG_SHUFFLE) != 0 ? 3 : 0;
        if (requested == PLAYBACKMODE_TOGGLE_NEXT_REPEAT) requested = group + mode.modeID % 3 + 1;
        if (requested == PLAYBACKMODE_TOGGLE_NEXT_RANDOM) requested = mode.modeID + (group == 0 ? 3 : -3);
        if (requested >= 1 && requested <= MODES.length) {
            PlaybackMode next = MODES[requested - 1];
            if (((next.modeFlag ^ mode.modeFlag) & PLAYMODEFLAG_SHUFFLE) != 0) {
                if (group == 0) {
                    Collections.shuffle(order);
                    Collections.swap(order, 0, order.indexOf(index));
                } else Collections.sort(order);
            }
            mode = next;
        }
        player.updatePlaybackMode(mode.modeID, 1);
    }

    private void skip(int distance) throws MethodException {
        int next = Math.floorMod(order.indexOf(index) + distance, order.size());
        select(order.get(next));
    }

    private int playhead() {
        long elapsed = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started);
        return (int) Math.max(0L, Math.min(duration[index], anchor + elapsed * rate));
    }

    private synchronized void tick() throws MethodException {
        if (player == null || !attached || rate == 0) return;
        int ms = playhead();
        if (state == PLAYBACKSTATE_PLAYING && ms >= duration[index]) {
            if (mode.scope == PLAYBACKSCOPE_FILE) select(index);
            else if ((mode.modeFlag & PLAYMODEFLAG_REPEAT) == 0 && order.get(order.size() - 1) == index) {
                select(order.get(0));
                playback(PLAYBACKSTATE_STOPPED);
            } else skip(1);
        } else if (ms / 1000 != position / 1000 || (rate != 1 && ms != position)) {
            position = ms;
            reportPosition(1);
        }
    }

    private void playback(int next) throws MethodException {
        playback(next, next == PLAYBACKSTATE_PLAYING ? 1 : 0);
    }

    private void playback(int next, int multiplier) throws MethodException {
        position = anchor = playhead();
        state = next;
        rate = multiplier;
        started = System.nanoTime();
        player.updatePlaybackState(state, 1);
        reportPosition(1);
    }

    private void seek(int direction, int speed) throws MethodException {
        int multiplier;
        switch (speed) {
            case PLAYBACKRATE_2X: multiplier = 2; break;
            case PLAYBACKRATE_4X: multiplier = 4; break;
            case PLAYBACKRATE_8X: multiplier = 8; break;
            case PLAYBACKRATE_16X: multiplier = 16; break;
            case PLAYBACKRATE_32X: multiplier = 32; break;
            case PLAYBACKRATE_64X: multiplier = 64; break;
            default: return;
        }
        if (direction == DIRECTION_FW) playback(PLAYBACKSTATE_SEEK_FASTFW, multiplier);
        if (direction == DIRECTION_BW) playback(PLAYBACKSTATE_SEEK_FASTBW, -multiplier);
    }

    private synchronized void play(String name, Object[] args) throws MethodException {
        player = (DSIMediaPlayerReply) args[args.length - 1];
        switch (name) {
            case "setNotification": snapshot(INITIAL); break;
            case "setActiveMedia":
                attached = (long) args[0] == DEVICE && (long) args[1] == MEDIUM;
                position = anchor = playhead();
                rate = 0;
                state = PLAYBACKSTATE_READY_TO_PLAY;
                snapshot(1);
                break;
            case "requestLocalPlayback":
                local = (boolean) args[0];
                features(1);
                break;
            case "play": case "resume": playback(PLAYBACKSTATE_PLAYING); break;
            case "pause": playback(PLAYBACKSTATE_PAUSED); break;
            case "stop": playback(PLAYBACKSTATE_STOPPED); break;
            case "seek": seek((int) args[0], (int) args[1]); break;
            case "setPlaybackMode": setMode((int) args[0]); break;
            case "skip":
                int direction = (int) args[0], count = (int) args[1];
                skip(direction == SKIP_NEXT_ENTRY ? count : direction == SKIP_PREV_ENTRY ? -count : 0);
                break;
            case "setEntry":
                int entry = locate((long) args[0]);
                if (entry >= 0) select(entry, (int) args[1]);
                break;
            case "setPlaySelection":
                int browser = (int) args[0];
                long id = (long) args[1];
                int chosen = id == 0 ? 0 : locate(id);
                if (chosen >= 0) select(chosen);
                player.responseSetPlaySelection(browser, chosen >= 0 ? SELECTIONRESULT_OK : SELECTIONRESULT_NOK);
                break;
            case "requestPlayView":
                int start = (int) args[1], length = (int) args[2], client = (int) args[3];
                int selected = locate((long) args[0]);
                // A zero-size lookup by entry ID asks for its current absolute index.
                if (selected >= 0 && length == 0) length = 1;
                if (selected >= 0) start = selected + Math.min(0, start);
                start = Math.max(0, start);
                player.responsePlayView(page(start, length), ORDERCRITERIA_RAW, start, client);
                break;
            case "requestDetailInfo":
                int track = locate((long) args[0]);
                if (track >= 0) player.responseDetailInfo(detail(track));
                break;
        }
    }

    // P3853 requires the search adapter before it publishes even a plain USB folder.
    // Keep this dependency local to Media. No global or navigation search service.
    static void registerBrowser(BundleContext context) {
        String api = MediaTrufflesSearchAdapter.class.getName();
        if (context.getServiceReference(api) != null) return;
        Hashtable<String, String> properties = new Hashtable<>();
        properties.put("apiType", "PRIVATE");
        properties.put("$app", "mw.media");
        properties.put("$bundle", "bench");
        context.registerService(api, new MediaTrufflesSearchAdapter() {
            public Single<Integer> prepareSearch(io.vavr.collection.List<String> tokens, UUID request) {
                return Single.error(new UnsupportedOperationException("No USB search index"));
            }
            public Observable<SearchAnswer> search(UUID request, Integer handle) {
                return Observable.error(new UnsupportedOperationException("No USB search index"));
            }
            public void cancelSearch(Integer handle) {}
        }, properties);
    }

    private final class Browser {
        private int mode, filter = DSIMediaBrowser.CONTENTFILTER_AUDIO;
        private long device, medium;

        private void root(DSIMediaBrowserReply reply, int valid) throws MethodException {
            boolean ready = device == DEVICE && medium == MEDIUM;
            ListEntry[] path = ready ? new ListEntry[]{
                new ListEntry(0L, "/", ALBUM, DSIMediaBrowser.CONTENTTYPE_FOLDER, 0, 0, new ListEntryExt())
            } : new ListEntry[0];
            reply.updateBrowseFolder(path, valid);
            reply.updateListSize(ready ? tracks.length : 0, 0, valid);
        }

        void browse(String name, Object[] args) throws MethodException {
            DSIMediaBrowserReply reply = (DSIMediaBrowserReply) args[args.length - 1];
            switch (name) {
                case "setNotification":
                    reply.updateBrowseMedia(device, medium, INITIAL);
                    reply.updateBrowseMode(mode, INITIAL);
                    reply.updateContentFilter(filter, INITIAL);
                    root(reply, INITIAL);
                    break;
                case "setBrowseMedia":
                    device = (long) args[0];
                    medium = (long) args[1];
                    reply.updateBrowseMedia(device, medium, 1);
                    root(reply, 1);
                    break;
                case "setBrowseMode": mode = (int) args[0]; reply.updateBrowseMode(mode, 1); break;
                case "setContentFilter": filter = (int) args[0]; reply.updateContentFilter(filter, 1); break;
                case "changeFolder":
                    root(reply, 1);
                    break;
                case "requestList":
                    int start = (int) args[2];
                    reply.responseList(page(start, (int) args[3]), start);
                    break;
                case "resetSelection": case "undoLastSelection":
                    reply.selectionResult(DSIMediaBrowser.SELECTIONRESULT_OK, DSIMediaBrowser.SELECTIONSTATE_NONE,
                            false, 0, 0, tracks.length, 0, 0);
                    break;
                case "addSelection":
                    boolean all = (boolean) args[0];
                    reply.selectionResult(DSIMediaBrowser.SELECTIONRESULT_OK,
                            all ? DSIMediaBrowser.SELECTIONSTATE_ALL : DSIMediaBrowser.SELECTIONSTATE_NONE,
                            false, 0, 0, tracks.length, all ? tracks.length : 0, 0);
                    break;
            }
        }
    }

    /** One local entertainment bus. Control requests and audio routes are separate. */
    private static final class Audio {
        private int route = CL_UNDEFINED;
        private boolean locked;

        synchronized void handle(String name, Object[] args) throws MethodException {
            DSIAudioManagementReply reply = (DSIAudioManagementReply) args[args.length - 1];
            int id = args[0] instanceof Integer ? (int) args[0] : CL_UNDEFINED;
            int terminal = args.length >= 3 && args[1] instanceof Integer ? (int) args[1] : 0;
            switch (name) {
                case "setNotification":
                    reply.updateAMAvailable(AMAVAILABLE_AVAILABLE, TERMINAL_SINGLE_USER_DEFAULT_TERMINAL, INITIAL);
                    reply.updateActiveConnection(route, 0, INITIAL);
                    reply.updateActiveEntertainmentConnection(route, 0, INITIAL);
                    break;
                case "requestConnection":
                    boolean entertainment = id == CL_ENT_AMP_MEDIA_MFP || id == CL_ENT_AMP_TUNER_FM ||
                            id == CL_ENT_AMP_TUNER_DAB;
                    if (!entertainment && id != CL_FCT_AMP_MUTE_USER && id != CL_FCT_AMP_ENT_SUPPRESSION &&
                            id != CL_FCT_AMP_ENT_TUNER_SUPPRESSION) {
                        reply.errorConnection(id, terminal, ERRORCODE_RR_NOT_IMPLEMENTED);
                        break;
                    }
                    reply.startConnection(id, terminal);
                    if (entertainment) {
                        route = id;
                        reply.updateActiveConnection(route, terminal, 1);
                        reply.updateActiveEntertainmentConnection(route, terminal, 1);
                    }
                    break;
                case "fadeToConnection": reply.fadedIn(id, terminal); break;
                case "releaseConnection":
                    reply.stopConnection(id, terminal);
                    if (route == id || id == CL_FCT_AMP_RELEASE_ALL) {
                        route = CL_UNDEFINED;
                        reply.updateActiveConnection(route, terminal, 1);
                        reply.updateActiveEntertainmentConnection(route, terminal, 1);
                    }
                    break;
                case "getActiveConnection": reply.updateActiveConnection(route, id, 1); break;
                case "getActiveEntertainmentConnection": reply.updateActiveEntertainmentConnection(route, id, 1); break;
                case "setVolumelock":
                    locked = (boolean) args[2];
                    reply.responseVolumelock(id, terminal, locked);
                    break;
                case "getVolumelock": reply.responseVolumelock(id, terminal, locked); break;
            }
        }
    }

    interface Service {
        void call(String name, Object[] arguments) throws MethodException;
    }

    static <T> T provide(Class<T> type, Service service) {
        return type.cast(Proxy.newProxyInstance(MediaLab.class.getClassLoader(), new Class<?>[]{type},
            (proxy, method, args) -> {
                String name = method.getName();
                if (method.getDeclaringClass() == Object.class) {
                    if ("hashCode".equals(name)) return System.identityHashCode(proxy);
                    if ("equals".equals(name)) return proxy == args[0];
                    return type.getSimpleName();
                }
                service.call(name, args);
                return null;
            }));
    }

    // The guest models a parked car with accessory power and ignition on.
    // Only answer subscriptions. There is no physical switch or reset path.
    private static void power(String name, Object[] args) throws MethodException {
        if (!"setNotification".equals(name)) return;
        DSIPowerManagementReply reply = (DSIPowerManagementReply) args[args.length - 1];
        int[] attrs = args.length == 1
            ? new int[]{DSIPowerManagement.ATTR_CLAMPSIGNAL, DSIPowerManagement.ATTR_DISPLAY1STATE,
                        DSIPowerManagement.ATTR_POWERMANAGEMENTSTATE}
            : args[0] instanceof int[] ? (int[]) args[0] : new int[]{(int) args[0]};
        for (int attr : attrs) {
            switch (attr) {
                case DSIPowerManagement.ATTR_CLAMPSIGNAL:
                    reply.updateClampSignal(new ClampSignal(true, true, false, false), INITIAL);
                    break;
                case DSIPowerManagement.ATTR_DISPLAY1STATE:
                    reply.updateDisplay1State(DSIPowerManagement.DISPLAYSTATE_ON, INITIAL);
                    break;
                case DSIPowerManagement.ATTR_POWERMANAGEMENTSTATE:
                    reply.updatePowerManagementState(DSIPowerManagement.POWERSTATE_MMI_ON,
                        DSIPowerManagement.POWEREVENT_NONE, INITIAL);
                    break;
            }
        }
    }

    private void register(Agent agent) throws Exception {
        agent.registerService(new DSIPowerManagementService(0, provide(DSIPowerManagementS.class, MediaLab::power)));
        agent.registerService(new DSIAudioManagementService(0, provide(DSIAudioManagementS.class, new Audio()::handle)));
        agent.registerService(new DSIMediaBaseService(0, provide(DSIMediaBaseS.class, this::base)));
        agent.registerService(new DSIMediaPlayerService(0, provide(DSIMediaPlayerS.class, this::play)));
        for (int i = 0; i < 3; i++) {
            agent.registerService(new DSIMediaBrowserService(i, provide(DSIMediaBrowserS.class, new Browser()::browse)));
        }
        try {
            PhoneLab.register(agent);
        } catch (Exception ex) {
            System.err.println("PhoneLab unavailable " + ex.getClass().getSimpleName());
        }
        System.err.println("MediaLab USB ready");
        while (true) {
            Thread.sleep(100);
            tick();
        }
    }

    public static void main(String[] args) {
        new Thread(() -> {
            try {
                while (Agent.getAgent() == null) Thread.sleep(100);
                if (Agent.getAgent().waitUntilAlive()) new MediaLab().register(Agent.getAgent());
            } catch (Exception ex) {
                System.err.println("MediaLab USB failed " + ex.getClass().getSimpleName());
            }
        }, "MediaLab").start();
        RadioLab.main(args);
    }
}
