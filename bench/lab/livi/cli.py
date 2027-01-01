"""One local entry point for the Audi A3 Virtual Lab."""
import argparse
import json
import os
import shutil
import subprocess
import sys

from . import build, session
from .wheel import KEYS, STEPS

PYTHON = build.PROJECT / ".local-mmi/linux/venv/bin/python"


def doctor():
    checks = {
        "linux_uid": os.getuid() == 1000 and session.RUNDIR.is_dir(),
        "docker": shutil.which("docker") is not None,
        "ffmpeg": shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None,
        "browser_server": PYTHON.is_file() and subprocess.run(
            [str(PYTHON), "-B", "-c", "import aiohttp"], timeout=8, capture_output=True).returncode == 0,
    }
    checks["runtime"] = checks["docker"] and build.image_id(build.RUNTIME) == build.RUNTIME
    try:
        checks["payload"] = build.verify_payload()
    except (ValueError, OSError):
        checks["payload"] = False
    usage = shutil.disk_usage(build.PROJECT)
    checks["free_space"] = usage.free >= 5 << 30
    return dict(ok=all(checks.values()), required=checks, disk_free_gib=round(usage.free / 2**30, 2),
                cpu=len(os.sched_getaffinity(0)), livi=build.VERSION, revision=build.REV,
                offline_archives=all((build.PACKAGE / f).is_file() for f in build.hashes("bundles")),
                kvm=os.access("/dev/kvm", os.R_OK | os.W_OK), physical_devices=False)


def parser():
    root = argparse.ArgumentParser(prog="audi-lab", allow_abbrev=False)
    commands = root.add_subparsers(dest="action", required=True)
    commands.add_parser("status", help="Stato della sessione isolata")
    commands.add_parser("doctor", help="Dipendenze e integrità del banco locale")
    aura = commands.add_parser("aura", help="Verifica il rientro fra due sorgenti sintetiche")
    aura.add_argument("operation", choices=("simulate",))
    apple = commands.add_parser("apple", help="Controlla il trasporto della finestra secondaria senza registrarla")
    inputs = apple.add_subparsers(dest="operation", required=True)
    for mode in ("check", "receive"):
        options = inputs.add_parser(mode, allow_abbrev=False,
                                    help="Prova sintetica locale" if mode == "check" else "Controlla una pipe G04 autorizzata")
        options.add_argument("--profile", choices=("standard", "widescreen"), default="widescreen")
        if mode == "check":
            fixture = options.add_mutually_exclusive_group()
            fixture.add_argument("--dual", action="store_true",
                                 help="Verifica due flussi sintetici indipendenti e il rientro di Alt1 con GNAV")
            fixture.add_argument("--compose", action="store_true",
                                 help="Verifica in memoria anche il riquadro di calibrazione GNAV")
        else:
            options.add_argument("--reviewed-window", action="store_true", required=True,
                                 help="Finestra autorizzata, verificata a vista e priva di dati personali")
    display = inputs.add_parser("display", allow_abbrev=False, help="Apri la finestra secondaria senza registrarla")
    display.add_argument("--profile", choices=("standard", "widescreen"), default="widescreen")
    display.add_argument("--port", type=int, default=3862)
    source = display.add_mutually_exclusive_group(required=True)
    source.add_argument("--simulate", action="store_true", help="Genera una sequenza locale di calibrazione")
    source.add_argument("--reviewed-window", action="store_true",
                        help="Usa una sola finestra già autorizzata, controllata a vista e priva di dati personali")
    web = commands.add_parser("dashboard", help="Apri la console su 127.0.0.1")
    web.add_argument("--port", type=int, default=3862)
    web.add_argument("--observe", action="store_true", help="Servi la console senza avviare un nuovo LIVI")
    hybrid = commands.add_parser("hybrid", help="Avvia P3853, J285 e LIVI con la stessa guida simulata")
    hybrid.add_argument("run", help="Nuova sessione Audi, ad esempio L9850")
    hybrid.add_argument("--tour", action="store_true", help="Riproduci il percorso automatico del laboratorio")
    hybrid.add_argument("--duration", type=int, metavar="SECONDI",
                        help="Durata osservazione J285 in guida manuale, da 240 a 7500 s (predefinita 600)")
    hybrid.add_argument("--rcs-thread", action="store_true",
                        help="Usa il profilo sperimentale J285 con RCS separato e serial8")
    hybrid.add_argument("--record", action="store_true", help="Registra anche le due finestre LIVI")
    hybrid.add_argument("--records", action="store_true", help="Invia al J285 i segnali aggiuntivi della guida simulata")
    hybrid.add_argument("--shared-media", action="store_true",
                        help="Mostra il brano locale di LIVI anche nella scheda musica simulata del quadro")
    hybrid.add_argument("--call-focus", action="store_true",
                        help="Pausa automatica durante le chiamate simulate, solo con --shared-media")
    hybrid.add_argument("--capture-ms", type=int, choices=(16, 33, 50, 100), default=100,
                        help="Intervallo minimo fra richieste di cattura al J285")
    hybrid.add_argument("--uart-delay-ms", type=int, default=0,
                        help="Ritarda il primo collegamento UART emulato, in millisecondi")
    hybrid.add_argument("--min-warmup", type=int, default=0, metavar="SECONDI",
                        help="Attendi almeno questo tempo dall’avvio di P3853 prima di avviare J285")
    operation = hybrid.add_mutually_exclusive_group()
    operation.add_argument("--execute", action="store_true", help="Senza questa opzione controlla solo il piano")
    operation.add_argument("--video", action="store_true", help="Esporta A1 e LIVI Main da una guida chiusa")
    operation.add_argument("--continuity", action="store_true",
                           help="Cerca riquadri neri in tutte le pubblicazioni A1 di una guida chiusa")
    livi = commands.add_parser("livi").add_subparsers(dest="livi", required=True)
    options = livi.add_parser("build", help="Ricompila in una cartella vuota dai pacchetti offline")
    group = options.add_mutually_exclusive_group()
    group.add_argument("--verify", action="store_true", help="Verifica solo i file esistenti")
    group.add_argument("--restore-images", action="store_true", help="Carica le immagini locali se assenti")
    for op, description in (("start", "Avvia LIVI senza telefono"),
                            ("cluster", "Avvia i due display e verifica la strumentazione"),
                            ("paired", "Avvia Main e Cluster con musica locale e centraline virtuali")):
        options = livi.add_parser(op, help=description)
        if op == "start":
            options.add_argument("--wayland-video", action="store_true",
                                 help="Profilo video locale, solo in P con quadro da 1920 px")
        options.add_argument("--width", type=int, choices=(1280, 1920), help="Larghezza del quadro")
        options.add_argument("--record", action="store_true", help="Fino a 3600 immagini distinte per finestra")
        options.add_argument("--serve", action="store_true", help="Servi anche la console sulla porta locale 3862")
    livi.add_parser("stop", help="Arresta solo la sessione LIVI di questo banco")
    livi.add_parser("snapshot", help="Salva le due finestre senza ridimensionamento")
    livi.add_parser("check", help="Rileggi e confronta i segnali nel core reale")
    report = livi.add_parser("report", help="Controlla i risultati della sessione")
    report.add_argument("--run", help="Identificativo UTC della sessione")
    export = report.add_mutually_exclusive_group()
    export.add_argument("--video", action="store_true", help="Esporta i due display e verifica i tempi")
    export.add_argument("--sync-audio", action="store_true", help="Recupera la coda AAC di una copia ibrida già chiusa")
    bench = livi.add_parser("benchmark", help="Misura le finestre fino al browser in una sessione dedicata")
    bench.add_argument("--seconds", type=int, help="Durata della guida, 15 s se omessa. Il video dura 24 s")
    bench.add_argument("--scenario", choices=("city", "highway", "video"), default="highway")
    bench.add_argument("--mode", choices=("livi", "drive"), default="livi")
    bench.add_argument("--record", action="store_true")
    video = livi.add_parser("video", help="Riproduci 24 s di video H.264 locale in LIVI con il quadro in P")
    video.add_argument("--verify", metavar="SESSIONE", help="Verifica una prova video precedente senza avviare LIVI")
    a1 = livi.add_parser("a1", allow_abbrev=False, help="Prova isolata LIVI verso il piano A1 del J285 fermo")
    a1.add_argument("cell", help="Nome della cella")
    a1.add_argument("run", help="Codice prova L seguito da 3–5 cifre")
    a1.add_argument("--csi-ms", type=int, default=200, choices=(80, 120, 160, 200, 250, 300))
    a1.add_argument("--compact-csi-ms", type=int, choices=(140, 150, 160, 170, 180, 190),
                    help="Prova a 200 ms in Classic. Accorcia l'intervallo solo dopo un invio Compact verificato")
    selection = a1.add_mutually_exclusive_group()
    selection.add_argument("--navi-ready", action="store_true",
                           help="Attendi entrambi i display sul computer di bordo e almeno tre battiti per lato")
    bc = a1.add_mutually_exclusive_group()
    bc.add_argument("--bc-stable", action="store_true",
                    help="Diagnostica L9818 con --navi-ready. Lo stato finale può impedire l'invio")
    bc.add_argument("--bc-age-ms", type=int, default=0, choices=(0, 3000, 5000),
                    help="Con --navi-ready richiedi questa permanenza sul computer di bordo prima di Navi")
    selection.add_argument("--navi-settle-ms", type=int, default=0, choices=(0, 1500, 3000, 5000),
                    help="Attesa del solo peer simulato dopo il primo stato operativo del quadro")
    a1.add_argument("--observer", choices=("full", "lifecycle"), default="full",
                    help="Campiona anche i moduli eseguiti per verificare l'avvio")
    a1.add_argument("--main-video", action="store_true",
                    help="LIVI Main, video locale numerato in P con verifica dei pixel A1")
    a1.add_argument("--view-once", action="store_true",
                    help="Una pressione VIEW in P a zero giri. LIVI riprende solo dopo il rilascio verificato")
    placement = a1.add_mutually_exclusive_group()
    placement.add_argument("--compact-left", dest="compact", action="store_const", const="view_left",
                           help="Con --navi-ready --view-once sposta LIVI a sinistra dopo la conferma di Compact")
    placement.add_argument("--compact-inset", dest="compact", action="store_const", const="view_inset",
                           help="In Compact lascia quattro pixel in più tra video e quadrante sinistro")
    a1.add_argument("--reproject", action="store_true",
                    help="Con VIEW verifica ogni pixel dopo il filtro GPU. Sugli archivi conserva il confronto diretto")
    operation = a1.add_mutually_exclusive_group()
    operation.add_argument("--execute", action="store_true", help="Usa una nuova cella. Senza opzioni verifica il piano")
    operation.add_argument("--verify", action="store_true", help="Ricontrolla un archivio esistente senza avviare VM")
    follow = livi.add_parser("follow", help="Leggi una singola guida Audi in corso su questo host")
    follow.add_argument("run", help="Codice prova L seguito da 3–5 cifre")
    follow.add_argument("drive", help="Cartella UTC della guida")
    follow.add_argument("--serve", action="store_true", help="Servi la console su 127.0.0.1")
    follow.add_argument("--record", action="store_true", help="Registra i display LIVI della guida")
    media = livi.add_parser("media", help="Lettore musicale del banco")
    media.add_argument("command", choices=("play", "pause", "toggle", "state"), nargs="?", default="play")
    wheel = livi.add_parser("wheel", help="Invia un comando dai tasti al volante")
    wheel.add_argument("key", choices=sorted((KEYS.keys() - {"voice"}) | STEPS.keys() | {"volume"}))
    wheel.add_argument("level", nargs="?", type=int, choices=range(41), metavar="0..40")
    touch = livi.add_parser("touch", help="Tocco sul display centrale 1280×720")
    touch.add_argument("x", type=int)
    touch.add_argument("y", type=int)
    scenario = commands.add_parser("scenario", help="Guida con le centraline simulate")
    scenario.add_argument("name", choices=("city", "highway", "manual", "park"))
    scenario.add_argument("--seconds", type=float)
    for name in ("drive", "cabin"):
        controls = commands.add_parser(name, help="Comandi del veicolo simulato")
        controls.add_argument("controls", type=json.loads, metavar="JSON")
    return root


def request(args):
    op = args.action if args.action != "livi" else args.livi
    if op == "scenario":
        request = dict(op=op, name=args.name)
        if args.seconds is not None:
            request.update(seconds=args.seconds)
        return request
    if op in ("drive", "cabin"):
        return dict(op=op, controls=args.controls)
    if op == "media":
        return dict(op=op, action=args.command)
    if op == "wheel":
        build.require((args.key == "volume") == (args.level is not None), "Only volume requires a level")
        return dict(op=op, key=args.key, level=args.level)
    if op == "touch":
        return dict(op=op, x=args.x, y=args.y)
    return dict(op=op)


def show(result):
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False), flush=True)
    if result.get("different") or result.get("ok") is False:
        return 1
    if result.get("event") == "wheel":
        r = result["result"]
        return int(not (r["received"] or r["status"] == "already_at_target"))
    return 0


def serve(port):
    build.require(PYTHON.is_file(), "Missing lab Python environment")
    os.execv(PYTHON, [str(PYTHON), "-B", "-m", "lab.livi.dashboard", "--port", str(port)])


def main():
    args = parser().parse_args()
    if args.action == "aura":
        from ..aura import simulate
        return show(simulate())
    if args.action == "apple":
        if args.operation == "display":
            from .apple_view import run
            return run(args)
        from .apple import run
        return show(run(args))
    if args.action == "hybrid":
        build.require(not args.call_focus or args.shared_media, "--call-focus requires --shared-media")
        if args.video or args.continuity:
            build.require(not (args.tour or args.duration is not None or args.rcs_thread or args.record
                               or args.records or args.shared_media or args.uart_delay_ms or args.min_warmup),
                          "Use --video or --continuity by itself on a closed run")
            if args.continuity:
                from .continuity import audit
                return show(audit(args.run))
            return subprocess.call([str(PYTHON), "-B", "-m", "lab.livi.hybrid", args.run], cwd=build.PROJECT)
        from .hybrid import run
        return show(run(args, PYTHON))
    if args.action == "dashboard":
        build.require(3000 <= args.port <= 65535, "Invalid port")
        if not args.observe and not session.status()["active"]:
            session.start()
            session.ask(dict(op="media"), timeout=18)
        serve(args.port)
    if args.action == "doctor":
        return show(doctor())
    if args.action == "status":
        return show(session.status())
    if args.action == "livi":
        if args.livi == "video":
            from .video import run
            return show(run(args.verify))
        if args.livi == "build":
            return build.build(args.verify, args.restore_images)
        if args.livi == "report":
            from .evidence import report, sync_audio
            if args.sync_audio:
                with build.locked("benchmark"):
                    return show(sync_audio(args.run))
            return show(report(args.run, args.video))
        if args.livi in ("benchmark", "a1"):
            if not (sys.prefix == str(PYTHON.parent.parent)):
                build.require(PYTHON.is_file(), "Missing lab Python environment")
                os.execv(PYTHON, [str(PYTHON), "-B", "-m", "lab.livi.cli", *sys.argv[1:]])
            if args.livi == "a1":
                from .a1 import run
            else:
                from .benchmark import run
            return show(run(args))
        if args.livi == "stop":
            result = session.stop()
            if "exits" in result:
                result["ok"] = all(code == 0 for code in result["exits"].values())
            return show(result)
        if args.livi in ("start", "cluster", "paired", "follow"):
            if args.livi == "follow":
                result = session.start(1920, args.record, exclusive=True, road=(args.run, args.drive))
            else:
                result = session.start(args.width or session.status().get("width", 1920), args.record,
                                       wayland_video=getattr(args, "wayland_video", False))
            build.require(result.get("ready"), "Windows are not ready")
            if args.livi != "start":
                result["readback"] = session.ask(dict(op="check"))
                result["ok"] = not result["readback"]["different"]
            if args.livi in ("paired", "follow"):
                result["media"] = session.ask(dict(op="media"), timeout=18)
            if args.serve:
                serve(3862)
            return show(result)
    if args.action == "scenario" and not session.status()["active"]:
        session.start()
    reply = session.ask(request(args), timeout=18)
    if reply.get("event") == "snapshot":
        path = session.dirs(session.identity())[1] / "data" / reply["file"]
        build.require(path.is_file() and path.stat().st_size > 0, "Missing capture")
        reply["path"] = str(path)
    return show(reply)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"audi-lab · {error}")
