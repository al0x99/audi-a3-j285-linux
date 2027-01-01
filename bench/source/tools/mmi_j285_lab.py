"""Cold, single-attempt SW0088 experiment. No external ports, no persistent disk."""
import argparse
from array import array
from collections import Counter
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import stat
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

import mmi_j285_board as board


ROOT = board.LOCAL / "j285/research-0088"
REGISTERS = "rax rbx rcx rdx rdi rsi rsp r8 r9 r11 r12 r13 r14 r15".split()
# Image segment, virtual PC, label, and either registers read before execution
# or a completed load/store. All PCs are specific to the SHA-pinned initrd.
SITES = """
0 12fd34 ipu.isr
0 12fda9 ipu.pci.scan rcx
0 12fdb7 ipu.pci.match
0 12fdfe ipu.bar rax
0 12fe35 ipu.irq rax
0 12feb5 ipu.register
0 12feba ipu.driver.result rax
15 14132 gss.normal
15 13c4a gss.bootloader
15 15385b spi.irq.result rax
15 1533d4 spi.tx.crc rax
15 153400 spi.tx.store mem
15 49f9e gss.ready.tx
15 1534d1 spi.crc.compare rax rdx
15 1534f5 spi.crc.fail
15 153dd0 spi.rx
15 15360e spi.ack.fail
15 1535a5 spi.ack
15 153fb1 spi.dispatch rdi rsi r11
15 4998c gss.rx rdi rsi
15 49bf9 gss.ready.rx
15 48b0c gss.request rsi rdx
15 4895e gss.restore
15 48a56 gss.communication
15 48a72 gss.app_run
15 48aaf gss.rte_start.result rax
15 48aee gss.broadcast
15 4a191 gss.reply.result rax
15 48e6e gss.hmi_connect rsi
15 47841 gss.mode.tx rsi
15 48ef1 gss.mode.cached mem
15 48efd gss.mode.replay rdi
15 7551e gss.bulk_size rsi
15 36cd6 gss.bulk_result rax
15 73d7b l4c.rx
15 7344f l4c.parse
15 75201 l4c.packet rdi rsi rdx
15 74c59 l4c.callback r11
15 3e3ea gss.clamp rsi rdx rcx r8
15 68df2 l4c.equipment rdi rsi
15 6ca61 l4c.equipment.audio mem
15 68e1d l4c.equipment.send rdi rsi rcx
15 3e5fe gss.equipment rsi rdx rcx r8
15 34304 bap.receive rdi rsi rdx
15 34462 bap.available rbx
15 32d17 bap.service.start rsi
15 8782f bap.start_lsg rsi rdx rcx
15 8a67e bap.init mem
15 8af62 bap.start.node mem
15 8bd8b bap.version.accepted mem
15 3466e bap.channel rsi rdx r8
15 8d953 bap.bus.result rax
15 8c967 bap.parse rax rbx rcx
15 8d3cf bap.lsg.state mem
15 8bee5 bap.receiver.state mem
15 8b040 bap.validation rax
15 8b1c0 bap.sequence rdi rsi rdx r8
15 3fd3a gss.speed rsi rdx rcx r8
15 4002d gss.rpm rsi rdx rcx r8
15 37ab6 gss.lvds.send rdi rsi rdx
15 68013 gss.lvds.packet rdi rsi rdx
15 40cf3 gss.rte_full
15 40cb6 gss.rte_notify
15 36d60 gss.rte_send
15 36d63 gss.rte_result rax
15 36e1e gss.rte_disconnected
15 4bd9c gss.alive.connect r13 r12 rbx
15 4ad3e gss.alive.timeout r13
30 15155 drm.register rdx
36 129d4 comm.result rax
36 1ca516b manager.run
36 1dadd1e manager.all.publish
36 1ca5326 manager.all
36 1ca4e3c manager.timer
36 1dc0225 ipc.manager.up
36 1dc159e ipc.kss.up
36 1dc0bce ipc.persist
36 1dc0fb2 ipc.mode rsi
36 1dca450 ipc.rte
36 1dc1c4b ipc.data rcx rbx rax r12
36 1dc2dc7 ipc.clamp
36 1dc300b ipc.speed
36 1dc2d61 ipc.rpm
36 1dc7531 ipc.equipment rcx rbx
36 1dc7570 ipc.equipment.audio mem
36 1dc75d3 ipc.equipment.navigation mem
36 1dc75de ipc.equipment.phone mem
36 1dc7627 rte.equipment rsi
36 1ca5383 manager.rte
36 1ca53ee manager.mode rsi
36 1ca53d3 manager.set_rte mem
36 1ca5447 manager.set_mode mem
36 1ca5202 manager.initial_rte mem
36 1ca5210 manager.wait rbx
36 1ca5215 manager.recheck_rte mem
36 1ca521b manager.check_mode mem
36 1ca5233 manager.start rdi
36 1ca5966 hmi.alive rsi rdx rcx
36 1ca59e4 alive.publish rsi
36 1daed08 alive.task rdi rsi
36 1dae290 alive.reply rdi
36 1e1d802 alive.store mem
36 1e1dcdf alive.check mem
36 1e1dd58 alive.reset mem
36 1e1de9b alive.failed r12
36 1e1debe alive.report rdi rsi rdx
36 1e1df01 alive.raise rdi rsi rdx
36 29fb9 hmi.queue rsi r11
36 1d0129e key.clamp rsi
36 1d014da app.clamp rsi
36 1daa95a speed.raw mem
36 1cedb0d speed.set rsi
36 1cedb27 speed.round rax
36 1cef955 speed.publish
36 1cfb004 consumption.read rax
36 b4a4ca rpm.raw mem
36 b4a4cc rpm.store mem
36 2c92c8 rpm.selector mem
36 103f13a rpm.tubes mem
36 12f849 gauge.track mem
36 1ca640f supervisor.draw
36 3024b start_hmi rdi
36 302a1 start.store mem
36 302a9 start.notify
36 2fd19 render.test mem
36 2fd28 render.wait
36 2fd2d render.wake
36 2fd3c render.consume mem
36 2fdd6 render.loop
36 2fe30 render.prepare
36 3011a render.advance r13
36 302bc render.enable rdi
36 300f4 render.sleep
36 335be render.frame rsi rdi rdx
36 3360a frame.time rax
36 336bf frame.flag mem
36 336e8 frame.init rdi rsi
36 12382f5 timer.proc1 rax
36 1238312 timer.proc2 rax
36 1238330 timer.proc3 rax
36 123834e timer.proc4 rax
36 123836c timer.proc5 rax
36 123838a timer.proc6 rax
36 12383aa timer.call r11 rdi rsi
36 12383ad timer.answer rax
36 123841b timer.generate r11 rdi rsi rsp
36 123841e timer.generated rax rsp
36 17d1b0f perf.dispatch mem
36 17d1b32 perf.thread_dispatch mem
36 17d1ccf perf.name_dispatch mem
36 17d1cf2 perf.name_thread_dispatch mem
36 1371b3a perf.create rdi rsi
36 1371be9 perf.locked
36 1372237 perf.setup rdi rsi rdx
36 137223c perf.ready rax
36 136c927 perf.enable
36 136c92c perf.enabled rax
36 142584b perf.device r11 rdi rsi
36 142584e perf.device_ready rax
36 1425880 perf.oa r11 rdi rsi
36 1425883 perf.oa_map rax
36 14350a2 perf.enter rdi rsi
36 14350a7 perf.entered rax
36 1561826 mailbox.request rdi rsi rdx rcx r8
36 156183a mailbox.data mem
36 156185d mailbox.command mem
36 1561869 mailbox.start mem
36 156186f mailbox.busy mem
36 156187b mailbox.done r8
36 1561881 mailbox.value mem
36 336ed frame.initialized rax
36 33717 frame.context mem
36 3375f frame.object mem
36 337b4 frame.lookup rax
36 33822 frame.create rax
36 33904 frame.attach rax
36 33971 frame.mode1 mem
36 33e7b frame.mode2 mem
36 1238495 timer.process rdi
36 12384c8 timer.end r11 rdi
36 1238451 timer.start rdi
36 1238480 timer.begin r11 rdi
36 339a8 frame.submit rdi rsi
36 33eca frame.alternate rdi rsi
36 339ad frame.return rax
36 33ecf frame.alt_return rax
36 30195 render.result rax
36 32d6c esel.render
36 3342f esel.update_error
36 3345b esel.update_ok
36 511d7 esel.draw
36 51230 esel.swap
36 11b3a08 esel.swap.request
36 11b3a0b esel.swap.result rax
36 1711f9e egl.display rax
36 1711fc5 egl.initialize rax
36 17119bd egl.config rax
36 1c4e29f drm.client rdx
36 1c4dce5 gbm.window rsi rdx rcx r8
36 1c4dcea gbm.result rax
36 1711d55 egl.surface.args rdi rsi rdx
36 1711d5a egl.surface rax
36 17120af egl.context.args rdi rsi rdx
36 17120b4 egl.context rax
36 17121e0 egl.bind.args rsp rdi rsi rdx rcx
36 17121e5 egl.bind.result rsp rax
36 1712259 egl.detach.args rsp rdi rsi rdx rcx
36 171225e egl.detach.result rsp rax
36 1711df7 egl.release.args rsp rdi rsi rdx rcx
36 1711dfc egl.release.result rsp rax
36 160742b egl.binding rbx r13 r12
36 160334e egl.rollback
36 1600455 egl.status rdi rsi
36 11f8172 program.load rdi rsi rcx
36 11f8192 program.query rdi rsi
36 11f8198 program.link rax
36 11f81a0 program.failed
36 12e0e95 driver.link rax
36 11f6c60 program.use rdi
36 11f728a program.uniforms rbx r15
36 1251510 gl.error.attempt rsi rdi
36 1251553 gl.error.origin mem
36 1251564 gl.error.short_origin mem
36 1251525 gl.error.store rsi
36 14be79c gl.error.read rax
36 1251d8a fbo.constant
36 1259121 fbo.driver
36 125915b fbo.result rax
36 11f836a fbo.setup rsi rdx rcx r8 r9
36 11b2e0e fbo.storage1 rdx rcx r8
36 11a10eb fbo.storage2 rdx rcx r8
36 11f853b fbo.attach1 rsi rdx rcx r8
36 11f86d4 fbo.attach2 rsi rdx rcx r8
36 1256cc9 fbo.check rdi rsi rdx
36 11f9efe fbo.bind1 rsi
36 11f9f60 fbo.bind2 rsi
36 11f9feb fbo.viewport rdi rsi rdx rcx
36 123ab00 alias.finish
36 123ab40 alias.flush
36 123ab80 alias.readpixels
36 11fa2bb draw.arrays rdi rsi rdx r11
36 11fad55 draw.elements1 rdi rsi rdx rcx r11
36 11fad90 draw.elements2 rdi rsi rdx rcx r11
36 11fb145 draw.elements3 rdi rsi rdx rcx r11
36 11fb176 draw.elements4 rdi rsi rdx rcx r11
36 11fb3cd draw.elements5 rdi rsi rdx rcx r11
36 11fa0b9 clear.first rdi
36 11fa10d clear.second rdi
36 11fa689 blit.first
36 11fa70c blit.second
36 1c4d702 swap.args rsp rdi rsi
36 1c4d707 swap.result rsp rax
36 1c4d773 swap.bo rax
36 1c4d956 swap.addfb1 rax
36 1c4d8ab swap.addfb2 rax
36 1c4d99a swap.display1 rsi rdx
36 1c4d8f1 swap.display2 rsi rdx
30 13db4 drm.plane rsi rcx
30 27d97 drm.atomic.result rax
36 15fed05 egl.post_subbuffer
36 16034cb swap.dispatch r11
36 1608002 swap.dri
36 1d34b5e mmi.received
36 1d268ae mmi.request.info rdi
36 1d268b9 mmi.request.context rax
36 1d269b3 mmi.request.event rsi
36 1d26ab7 mmi.response.event rsi
36 1d27760 mmi.stored mem
36 1d277f4 mmi.sync_active mem
36 1d2784f mmi.sync_default mem
36 1d29e6a cluster.sync mem
36 1d27787 mmi.context rcx
36 1d27791 mmi.state rax
36 1d403f4 sync.event rbx r14 r12
36 1d405e9 sync.transition rbx r12 r15
36 1d2c015 sync.accept rsi
36 1d2c06b sync.configured rax rbx
36 1d2c1a9 sync.display rsi rdx rcx
36 1cadc47 sync.audio mem
36 1cadc73 sync.navigation mem
36 1cadc5d sync.phone mem
36 1d291b1 sync.focus r12
36 1d291b7 sync.focus_gate mem
36 1d29e70 sync.lvds_gate mem
36 1d309dd sync.annotation_gate mem
36 1d30a39 sync.annotation_event rsi
36 11669f5 video.parse rsi rdx rcx r8
36 1166a6b video.lines rdi rsi rdx
36 1166a70 video.parse.result rax
36 1168052 video.format rsi
36 116a592 video.format.bits mem
36 116ab80 video.tag mem
36 116ab85 video.sender mem
36 116ab90 video.version mem
36 116acc2 video.header.result rax r12
36 116acd9 video.mask mem
36 1166a80 video.dm rax
36 1166ab4 video.dm.counter rax
36 1166aec video.dm.iterator rax
36 1166fea video.type2 rax
36 1167037 video.hmi.counter rax
36 1167071 video.hmi rax
36 1162d7d ipu.capture rdi
36 1162d9d ipu.capture.call rdi
36 1167e38 ipu.mode mem
36 1167e68 ipu.lvds rdi
36 1167e6d ipu.lvds.result rax
36 1167cdf ipu.init.request
36 1167ce4 ipu.init rax
36 1237b9f ipu.north.result rax
36 1609955 ipu.initialize
36 16099a1 ipu.open.result rax
36 16099d7 ipu.memory.result rax
36 1609a16 ipu.framebuf.result rax
36 1609a42 ipu.allocate.result rax
36 1609c6b ipu.setup.result rax
36 1237ba4 ipu.initialize.result rax
36 1ca42df system.check.error rdi rsp
36 160c220 ipu.write rdi rsi rdx
36 160c1ec ipu.read rdi rsi
36 160c229 ipu.write.result rax
36 160c212 ipu.read.result rax
36 160945d ipu.compare rax r15 r13
36 160a03c ipu.ready rax
36 1237d6d ipu.gpio.read rsi rdx
36 1237d72 ipu.gpio.result rax
36 1237d76 ipu.gpio.value mem
36 1237d9d ipu.start.gate rax rbx
36 1237dd8 ipu.start rdi
36 1237ddd ipu.start.result rax
36 1237f3d ipu.get.result rax
36 ce7849 lvds.show rax
36 1d0cfdf lvds.send rsi rdx rcx
36 32e46 ipu.lock.store mem
36 160cd63 lvds.open rsi rdx
36 160cd68 lvds.open.result rax
36 160c8fd lvds.write rdi rsi
36 160c8bf lvds.read rdi rdx
36 160cb0a lvds.bus.result rax
36 160cb12 lvds.csi mem
36 160ce39 lvds.sequence rax
36 1237d2b lvds.initialized rax
36 160c6d4 adv.open rsi rdx
36 160c6d9 adv.open.result rax
36 160c4b0 adv.configure rdi rsi
36 160c3bb adv.target.write rdi rsi rdx
36 160c3f8 adv.target.result rax
36 160c449 adv.write rdi rsi
36 160c473 adv.write.result rax
36 160c75c adv.configure.result rax
36 1237d11 adv.initialized rax
36 1167d40 ipu.receivers.result rax
36 160b0c6 ipu.stream.open rdi rsi
36 1167d8b ipu.stream.lvds rax
36 1167df4 ipu.stream.analog rax
36 160b3f5 ipu.wait.response rax rbx r12
36 160b0a2 ipu.drain rdi rsi
36 160afa7 ipu.buffer.ready rax rdi
36 160afca ipu.buffer.enqueue r13 rcx rsi
36 160c190 ipu.buffer.head mem
36 160be20 ipu.buffer.clear mem
36 11664ba lvds.lock rax
36 160cf46 lvds.stream
36 116832a ipu.receive rax
36 1168378 ipu.poll rax
36 1168445 ipu.lock rax
36 116858a ipu.frame rsi rdx r8
36 116835d ipu.consumer.wait rsi
36 1168362 ipu.consumer.locked
36 116640c ipu.recovery.wait rsi
36 1166411 ipu.recovery.locked
36 1166552 ipu.recovery.unlock
36 1168c48 ipu.expired
36 1168d2c ipu.timer.notify
36 1168ae2 ipu.traceback.notify
36 11680a9 ipu.timer.arm rsi rdx
36 1168526 ipu.timer.rearm rsi rdx
36 104c78f video.update
36 115bb4c video.source_length mem
36 113360d video.event rsi rdx r11
36 34a31 video.buffer rdx rcx
36 1166d6d lvds.raster r11 rsi rdx rcx r8 r9
36 11649ee lvds.texture r11 rsi rdx r9 rsp
36 11649f1 lvds.texture.result rax rsp
36 11f646c lvds.upload r12 r8 r9 rax r11 rsp
36 11f646f lvds.upload.return r12 rsp
36 34084 lvds.display rsi rdx rcx r8 r9
36 347e1 lvds.surface rsi rdx rcx
36 34253 lvds.layer r8 rdx rcx
36 37588 lvds.binding rdi rdx
36 375c3 lvds.bind_call rdx r11
36 3a951 video.result rax
36 1d308f3 video.length mem
36 1d3094b video.duplicate rax
36 1d29d03 cluster.tx rcx rax
36 1d68f02 cluster.backlight rbx
36 1d7401f display.backlight rsi
36 1d0be3a display.app rsi
36 1dc074e display.gss rsi
36 cf381d scene.wait_assets mem
36 cf385a scene.ready mem
36 cf3d5e scene.ignition mem
36 cf3d9b scene.enter mem
36 cf9bdd scene.early_asset rax
36 cf9c51 scene.warning rax
36 cf9cc1 scene.clamp15 rax
36 1d3346b cluster.regular
36 1d33111 cluster.context rsi
36 1d30a05 cluster.annotation mem
36 f9c347 main.connected mem
36 f9c35a audio.fsg mem
36 f9c378 lvds.defect mem
36 f9c38a media.tab mem
36 f9c3cd media.init rcx rbx
36 39fa32 media.visibility.fade mem
36 39fa9a media.visibility.fsg mem
36 39fac5 media.visibility.gates rdi rsi rdx rax
36 39fad2 media.visibility.result rcx
36 31a39 anim.raw rax rdx rbx r12
36 31a52 anim.step rdx r12
36 2fe65 anim.timer rsi
36 dfcd37 fade.start
36 fbbefd fade.duration mem
36 fc49a6 fade.tab.duration mem
36 fc4abc fade.long_delay mem
36 fc4aca fade.delay rcx
36 da49ec fade.tab.start rdi
36 d9b63c fade.animated mem
36 d9b660 fade.fixed mem
36 ddc0aa fade.direct mem
36 de75c4 fade.sample mem
36 de75e9 fade.window rdx
36 de7570 fade.mode.src mem
36 de757b fade.mode.queue mem
36 bc420a fade.mode.dest mem
36 bc40d0 fade.tab.dest mem
36 b412d9 audio.fsg.set mem
36 b50589 main.connected.set mem
36 b4ef87 lvds.defect.set mem
36 1d2ba98 anno.context rax r12
36 1d2baa4 anno.received.skin mem
36 1d2baa8 anno.skin mem
36 1d2bab6 anno.match mem
36 1d7424d audio.fsg.default rsi
36 1cb271b audio.fsg.input mem
36 1dbd43f bap.reply rsi rdx rcx
36 1ce616d bap.mask rsi
36 1ce60ea bap.kl15 mem
36 1ce60f0 bap.installed mem
36 1ce60f6 bap.route mem
36 1ce60fc bap.media mem
36 1ce6102 bap.present mem
36 1ce6115 bap.start.mask r12
36 1ca7598 bap.start rsi rdx rbx
36 1e1ab58 bap.asg mem
36 1dd6178 bap.audio rsi rdx r8
36 1dcc0f0 bap.valid mem
36 1cb26eb bap.op mem
36 1cb26f7 bap.hmi mem
36 1d264ce main.active mem
36 1d264d4 main.ready mem
36 1d264da main.match mem
36 1d2650c main.show rsi
36 1d2655b main.hide rsi
36 b50f53 lvds.visible.write mem
52 14a8e audio.hardware rax
52 18dc1 audio.i2c rax
52 18df8 audio.output rax
52 18e1f audio.dac rax
52 10a71e audio.target rdx
52 10ad37 audio.irq.wait
52 10ad3c audio.irq.done
52 10ad61 audio.irq.status rax
52 2c7f1 audio.open rax
52 2b437 audio.write
52 2b43c audio.write.result rax
52 14c68 audio.alive
52 14c6d audio.alive.result rax
"""

MFL_KEYS = {"right": 2, "left": 3, "up": 4, "down": 5, "ok": 7, "view": 0x23}
MMI_EQUIPMENT = {"none": 0, "audio": 1, "navigation": 2, "phone": 4, "all": 7}
AUDIOSD_NODE = {"installed": 1, "advertised": 2, "configured": 3, "catalog": 4}

DISPLAY_SITES = """
15 3f36f gss.mfl rsi rcx r8
36 1dc32cd ipc.mfl rcx rbx
36 1dc33a2 rte.mfl rsi
36 1d01bd9 key.mfl rdi rsi
36 1d02052 key.convert rsi
36 1d019b6 key.view.guard mem
36 1d019c0 key.view.code mem
36 1d01a25 key.view.release rsi
36 1d0012f key.sync.1 rax
36 1d0036e key.sync.2 rax
36 1d00442 key.hmi rsi
36 1dc21b0 ipc.clock rcx rbx
36 1ced63f hmi.clock rsi
36 1dc4324 ipc.language rcx rbx
36 1ce64ce language.set rsi
36 1c7b33b language.global rsi
36 1dc6a92 ipc.design rcx rbx
15 6d22c l4c.coding mem
15 3e4aa gss.coding rsi rcx r8
15 3e996 gss.design rsi rcx r8
36 1dc67bc ipc.coding rcx rbx
36 1dc6949 ipc.coding.variant mem
36 1dc6a7a rte.coding rsi
36 1d02742 design.coding mem
36 1d02749 design.selection mem
36 1d0278d design.skin rsi
36 1d027e3 design.received mem
36 1d02c26 design.variant.set mem
36 1d32348 anno.default mem
36 1d30876 anno.update mem
36 1d02770 design.publish rsi rdx
36 b3ff68 design.store mem
36 fcfdb2 design.variant mem
36 c93915 gauge.curve mem
36 ca55e1 design.axes rdx rcx
36 ca55e6 design.match rax
36 c9396b gauge.selected rsi rdi rdx rax
"""

APP_SITES = """
36 1dada4e app.enqueue rdx rsi rdi
36 1daec6f app.depth r12 rax rbx
36 1daf2bf app.batch rdx rbx
36 1daf34a app.lock rbx rsp
36 1daf34f app.locked rbx rsp
36 1dae0cc app.event r13 rax rsp
36 1dae14e app.target rcx r8 rsi rsp
36 1dae161 app.handler r11 r13 rsp
36 1dae164 app.return r13 rsp
"""


def capture_sites(root, ram, base, image):
    """Derive lookup return PCs and call/return pairs from the pinned ESEL load."""
    origin = 0x10000
    _, first, _, size = struct.unpack_from("<4I", ram, 16 + 24*41)
    span = (first-base, first-base+size)
    exports = board.graphics_sites(image, span)
    lookup = exports[3 + board.EGL_APIS.index("eglGetProcAddress")]
    sites = {}
    for m in re.compile(rb"\xbf(....)\xe8(....)", re.S).finditer(image, *span):
        if origin + m.end() + struct.unpack("<i", m[2])[0] != lookup:
            continue
        offset = struct.unpack("<I", m[1])[0] - origin
        name = bytes(image[offset:offset+64]).split(b"\0", 1)[0]
        if not re.fullmatch(rb"gl[A-Za-z0-9_]{1,61}", name):
            raise ValueError("Invalid SW0088 dispatch name")
        sites[m.end()] = name
    if len(sites) != 498:
        raise ValueError("Incomplete ESEL function table")
    for m in re.compile(rb"\x49\xff\xd3").finditer(image, 0x11a0000 - origin, span[1]):
        sites[m.start()] = b"C"
        sites[m.end()] = b"R"
    if not 498 < len(sites) < 8192 or sites.get(0x11fad55-origin) != b"C":
        raise ValueError("Unexpected ESEL call distribution")
    with (root/"gles.sites").open("xb") as out:
        for offset, name in sorted(sites.items()):
            out.write(struct.pack("<II16s64s", origin+offset, base+offset,
                                  image[offset:offset+16], name))


def build_probe(root, capture=False, app_trace=False, display_trace=False):
    ram = (root / "stage.initrd").read_bytes()
    regions = {}
    for _, first, last in (("Kernel", 0, 0), *board.HMI_REGIONS):
        image = bytearray()
        for i in range(first, last + 1):
            start, address, packed, raw = struct.unpack_from("<4I", ram, 16 + 24*i)
            if i == first:
                base = address
            if address != base + len(image) or start + packed > len(ram):
                raise ValueError("Noncontiguous or truncated SW0088 image")
            image.extend(board.decompress_lz4(ram[start:start+packed], raw))
        regions[first] = (base, image)
    entries, data = [], bytearray()
    probes = SITES + (APP_SITES if app_trace else "") + (DISPLAY_SITES if display_trace else "")
    for line in probes.splitlines():
        if not line.strip():
            continue
        segment, pc, label, *regs = line.split()
        va = int(pc, 16)
        base, image = regions[int(segment)]
        off = va - (base if int(segment) == 0 else 0x10000)
        if not 0 <= off <= len(image)-16 or len(regs) > 6:
            raise ValueError(f"Bad site {label}")
        indices = bytes([255] if regs == ["mem"] else [REGISTERS.index(r)+1 for r in regs])
        pa = base + off
        entries.append(dict(label=label, va=va, pa=pa, regs=regs))
        data.extend(struct.pack("<II16s6s", va, pa, image[off:off+16], indices))
    if len({s['label'] for s in entries}) != len(entries) or len({s['pa'] for s in entries}) != len(entries):
        raise ValueError("Duplicate observation")
    (root / "lifecycle.sites").write_bytes(struct.pack("<I", len(entries)) + data)
    flags = ["-dynamiclib", "-Wl,-undefined,dynamic_lookup"] if sys.platform == "darwin" else ["-shared"]
    glib = subprocess.check_output(["pkg-config", "--cflags", "glib-2.0"], text=True, timeout=5)
    subprocess.run(["clang", "-fPIC", "-O2", "-fvisibility=hidden", *flags, "-I", board.EMU,
                    *shlex.split(glib), "-o", "lifecycle.so", Path(__file__).with_name("mmi_j285_lifecycle.c").resolve()],
                   cwd=root, check=True, timeout=30)
    if capture:
        capture_sites(root, ram, *regions[36])
        subprocess.run(["clang", "-fPIC", "-O2", "-fvisibility=hidden", *flags, "-I", board.EMU,
                        *shlex.split(glib), "-o", "gles.so", Path(__file__).with_name("mmi_j285_capture.c").resolve()],
                       cwd=root, check=True, timeout=30)
    return entries


def decode(trace, entries):
    lines = trace.read_text().splitlines()
    if not lines or not lines[0].startswith("origin ") or not lines[-1].startswith("end "):
        raise RuntimeError("Incomplete lifecycle trace")
    origin = int(lines[0].split()[1])
    header = lines[0].split()
    prefix = int(header[2]) if len(header) == 3 else 128
    if not 0 < prefix <= 512 or len(header) not in (2, 3):
        raise ValueError("Invalid sample limit")
    finish = int(lines[-1].split()[1])
    events, totals, seen = [], {}, set()
    for line in lines[1:-1]:
        kind, index, *values = line.split()
        i = int(index)
        if kind == "boot":
            t, = map(int, values)
            if not origin <= t <= finish or not 0 <= i <= 8:
                raise ValueError("Invalid loader event")
            events.append(dict(us=t-origin, name=f"loader.{i}" if i < 8 else "loader.complete"))
            continue
        if not 0 <= i < len(entries):
            raise ValueError("Unknown observation index")
        name, regs = entries[i]["label"], entries[i]["regs"]
        if kind == "sum":
            n, last, translated, rejected = map(int, values)
            if name in totals or min(n, last, translated, rejected) < 0 or bool(n) != bool(last):
                raise ValueError(f"Inconsistent summary for {name}")
            totals[name] = dict(count=n, last_us=last-origin if n else None,
                                translations=translated, mismatches=rejected)
            continue
        when, cpu, n = map(int, values[:3])
        if not origin <= when <= finish or not 0 <= cpu < 8 or n < 1 or (i, n) in seen:
            raise ValueError(f"Inconsistent event for {name}")
        seen.add((i, n))
        event = dict(us=when-origin, name=name, cpu=cpu, n=n)
        if kind in ("rd", "wr") and regs == ["mem"]:
            address, size, value, *physical = values[3:]
            if int(size) not in (1, 2, 4, 8):
                raise ValueError(f"Unsupported memory value for {name}")
            event.update(access=kind, address=int(address,16), size=int(size), value=int(value,16))
            if physical:
                event.update(pa=int(physical[0],16), device=" ".join(physical[1:]))
        elif kind == "pc" and regs != ["mem"]:
            event.update({k: None if v == "?" else int(v, 16)
                          for k, v in zip(regs, values[3:], strict=True)})
        else:
            raise ValueError(f"Unexpected sample for {name}")
        events.append(event)
    if len(entries) != len(totals):
        raise ValueError("Missing summary records")
    for i, site in enumerate(entries):
        s = totals[site["label"]]
        if (s["count"] and (not s["translations"] or not 0 <= s["last_us"] <= finish-origin)) or any(
                (i, n) not in seen for n in range(1, min(s["count"], prefix)+1)):
            raise ValueError(f"Inconsistent trace for {site['label']}")
    if any(n > totals[entries[i]["label"]]["count"] for i, n in seen):
        raise ValueError("Sample count exceeds total")
    return origin, sorted(events, key=lambda e: e["us"]), totals


def mono_us():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


CSI_RASTER = 1920 * 720 * 4


def csi_packet(seq, now, pixels, reference=None):
    if len(pixels) != 15360 or any(pixels[3::4]):
        raise ValueError("Expected two 1920-pixel RGBX lines with X=0")
    tag = b"J285CSI2" if reference is not None else b"J285CSI1"
    return struct.pack("<8sIIQ", tag, seq, zlib.crc32(pixels), now) + pixels + (reference or b"")


class ClusterInput:
    """Transport a fresh P3853 annotation pair or an explicit offline control."""

    def __init__(self, path, output, root, source, band, video=False):
        self.path, self.output, self.root = path, output, root
        self.source, self.events = source, []
        self.video, self.video_key = video, None
        self.video_id = self.video_crc = 0
        self.saved_video = set()
        self.capture = None
        self.due = self.frame = 0
        self.instance = None
        self.pixels = None
        self.worker = None
        self.error = None
        self.stop = threading.Event()
        if source != "live":
            self.pixels = bytes(15360) if not band else self.read(band, 15360)
            csi_packet(1, 0, self.pixels)
            (output / "source.rgbx").write_bytes(self.pixels)

    @staticmethod
    def read(path, size):
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(size + 1)
        if len(data) > size:
            raise ValueError("Oversized CSI input")
        return data

    def live(self, now):
        socket_path = (self.root / "r.sock").absolute()
        if (self.path / "r.sock").readlink() != socket_path:
            return
        info = socket_path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            return
        instance = f"{info.st_ino}-{info.st_ctime_ns}"
        data = json.loads(self.read(self.path / "cluster.json", 2048))
        required = dict(source="P3853", hmi="BrowserFpk", dm="mcp_displaymanager",
                        instance=instance, width=1920, height=2, format="RGBX")
        if (not isinstance(data, dict) or any(data.get(k) != v for k, v in required.items())
                or any(type(data.get(k)) is not int for k in ("frame", "host_us", "hmi_counter", "dm_counter"))
                or self.instance not in (None, instance) or not 0 <= now-data["host_us"] <= 2500000
                or not self.frame < data["frame"] <= 0xffffffff
                or data["dm_counter"] != (data["frame"]-1) % 256 or not 0 <= data["hmi_counter"] <= 255):
            return
        pixels = self.read(self.path / "cluster.rgbx", 15360)
        if (len(pixels) != 15360 or hashlib.sha256(pixels).hexdigest() != data.get("sha256")
                or any(pixels[3::4]) or pixels[4] != data["hmi_counter"]
                or pixels[2004] != data["dm_counter"]):
            return
        self.instance = instance
        return data, pixels

    def raster(self, data):
        # KOMBI_NATIVE is legitimately annotation-only. A malformed video
        # manifest, on the other hand, must never fall back to a previous image.
        if not any(k.startswith("video_") for k in data):
            return 0, 0
        capture = data.get("video_capture")
        captured = data.get("video_host_us")
        identity = (capture, captured, data.get("video_sha256"), data.get("video_screen"))
        if (type(capture) is not int or capture <= 0 or type(captured) is not int
                or not 0 < captured <= data["host_us"]
                or (self.capture and (capture < self.capture[0] or captured < self.capture[1]
                                      or (capture == self.capture[0] and identity != self.capture)))):
            raise ValueError("Invalid BrowserFpk capture identity")
        if (data.get("video_source") != "BrowserFpk" or data.get("video_format") != "BGRX"
                or not isinstance(data.get("video_screen"), str) or not data["video_screen"]
                or any(type(data.get(k)) is not int for k in ("video_width", "video_height", "video_frame"))
                or (data["video_width"], data["video_height"], data["video_frame"]) != (1920, 720, data["frame"])):
            raise ValueError("Invalid BrowserFpk video metadata")
        path = self.path / "cluster-video.bgrx"
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != CSI_RASTER:
            raise ValueError("Invalid BrowserFpk surface")
        key = (info.st_ino, info.st_ctime_ns, info.st_mtime_ns, data.get("video_sha256"))
        if self.video_key != key:
            raster = self.read(path, CSI_RASTER)
            if (len(raster) != CSI_RASTER or raster[3::4].count(0) != CSI_RASTER//4
                    or hashlib.sha256(raster).hexdigest() != data.get("video_sha256")):
                raise ValueError("Inconsistent BrowserFpk raster")
            seq, crc = self.video_id + 1, zlib.crc32(raster)
            temp = self.root / "csi-video.tmp"
            with temp.open("wb") as stream:
                stream.write(struct.pack("<II", seq, crc))
                stream.write(raster)
            temp.replace(self.root / f"csi-video-{seq & 1}.bin")
            self.video_key, self.video_id, self.video_crc = key, seq, crc
            sha = data["video_sha256"]
            limit = 4 if data["video_screen"] == "ENTERTAINMENT_FPK_INIT" else 24
            if sha not in self.saved_video and len(self.saved_video) < limit:
                (self.output / f"csi-{seq:04d}.bgrx").write_bytes(raster)
                self.saved_video.add(sha)
        self.capture = identity
        return self.video_id, self.video_crc

    def sample(self):
        now = mono_us()
        if now < self.due:
            return
        reference = None
        if self.source == "live":
            try:
                pair = self.live(now)
                if pair is None:
                    return
                data, pixels = pair
                if self.video:
                    seq, crc = self.raster(data)
                    reference = struct.pack("<II", seq, crc)
                    data.update(video_id=seq, video_crc32=crc)
            except (OSError, ValueError):
                return
        else:
            pixels = self.pixels
            data = dict(source=self.source, frame=self.frame+1, host_us=now,
                        sha256=hashlib.sha256(pixels).hexdigest())
            self.due = now + 80000
        self.frame = data["frame"]
        body = csi_packet(self.frame, data["host_us"], pixels, reference)
        temp = self.root / "csi.tmp"
        temp.write_bytes(body)
        now = mono_us()
        temp.replace(self.root / "csi.bin")
        packed = bytearray(pixels)
        packed[0::4], packed[2::4] = pixels[2::4], pixels[0::4]
        self.events.append(dict(data, sent_us=now, crc32=zlib.crc32(pixels),
                                bgrx_crc32=zlib.crc32(packed)))
        if self.source == "live" and len(self.events) <= 8:
            (self.output / f"cluster-{self.frame:06d}.rgbx").write_bytes(pixels)

    def start(self):
        # A scanout request may wait for an entire guest render. Keep the
        # 10 Hz annotation producer independent of it.
        if self.source == "live":
            self.worker = threading.Thread(target=self.pump, name="j285-csi")
            self.worker.start()

    def pump(self):
        try:
            while not self.stop.wait(0.01):
                self.sample()
        except Exception as error:
            self.error = error

    def tick(self):
        if self.error is not None:
            raise RuntimeError("CSI transport failed") from self.error
        if self.worker is None:
            self.sample()

    def close(self):
        if self.worker is not None:
            self.stop.set()
            self.worker.join()
        save(self.output / "cluster-source.json", self.events)


class VehicleInput:
    """Translate a local viewer request into the next acknowledged SPI sample."""

    def __init__(self, path, output, root, mfl=False):
        self.path, self.output, self.root = path, output, root
        self.mfl = mfl
        self.state = dict(instance=os.urandom(16).hex(), seq=0, speed_kmh=0, tach_rpm=0)
        self.pending = None
        self.events = []
        self.due = 0
        self.clear()

    def clear(self):
        for name in ("vehicle.json", "vehicle-request.json", ".vehicle.tmp"):
            (self.path / name).unlink(missing_ok=True)

    def receive(self, now):
        try:
            fd = os.open(self.path / "vehicle-request.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                body = stream.read(513)
            if len(body) > 512:
                return
            data = json.loads(body)
        except (OSError, ValueError):
            return
        if (not isinstance(data, dict) or data.get("instance") != self.state["instance"] or
                any(type(data.get(k)) is not int for k in ("seq", "speed_kmh", "tach_rpm", "host_us")) or
                not self.state["seq"] < data["seq"] <= 0xffffffff or not 0 <= now-data["host_us"] <= 2500000
                or not 0 <= data["speed_kmh"] <= 300 or not 0 <= data["tach_rpm"] <= 8000):
            return
        command = {k: data[k] for k in ("instance", "seq", "speed_kmh", "tach_rpm")}
        packet = struct.pack("<IHH", command["seq"], command["speed_kmh"], command["tach_rpm"])
        if "key" in data:
            if not self.mfl or not isinstance(data["key"], str) or data["key"] not in MFL_KEYS:
                return
            command["key"] = data["key"]
            packet += bytes([MFL_KEYS[data["key"]]])
        tmp = self.root / "vehicle.tmp"
        tmp.write_bytes(packet)
        tmp.replace(self.root / "vehicle.bin")
        self.pending = command
        self.events.append(dict(name="vehicle.request", host_us=now, issued_us=data["host_us"], **command))

    def sample(self):
        now = mono_us()
        if self.pending:
            try:
                ack = (self.root / "vehicle.ack").read_bytes()
            except FileNotFoundError:
                ack = b""
            if ack == struct.pack("<I", self.pending["seq"]):
                self.state, self.pending = self.pending, None
                self.events.append(dict(name="vehicle.spi_ack", host_us=now, **self.state))
                self.due = 0
        if not self.pending:
            self.receive(now)
        if now >= self.due:
            tmp = self.path / ".vehicle.tmp"
            with tmp.open("x") as stream:
                state = dict(self.state, host_us=now)
                if self.mfl:
                    state["mfl"] = True
                json.dump(state, stream)
            tmp.replace(self.path / "vehicle.json")
            self.due = now + 500000

    def close(self):
        self.clear()
        save(self.output / "vehicle.json", self.events)


class LivePlane:
    """Publish only a fresh A1 scan from this run. The metadata commits the frame."""

    def __init__(self, path, output, record_changes, cycles=0):
        path.mkdir(mode=0o700, exist_ok=True)
        board.private_directory(path)
        self.path, self.output = path, output
        self.saved = set() if record_changes else None
        self.limit = min(128, 32 + 24 * cycles)
        self.due, self.last, self.frames = 0, None, []
        self.clear()

    def clear(self):
        for name in ("current.json", "current.bgrx", ".plane.tmp"):
            (self.path / name).unlink(missing_ok=True)
        self.last = None

    def publish(self, name, data):
        pending = self.path / ".plane.tmp"
        with pending.open("xb") as stream:
            stream.write(data)
        pending.replace(self.path / name)

    def sample(self, root, state):
        if not state or state["blockedMask"] or not state["different"] or state.get("planeEnables") != ["A1"]:
            if self.last and state:
                self.clear()
            return
        now = mono_us()
        if now < self.due:
            return
        self.due = now + 240000
        frame, different, bmp = board.snapshot(root)
        if not different:
            self.clear()
            return
        pixels = memoryview(bmp)[54:]
        sha = hashlib.sha256(pixels).hexdigest()
        if self.last != sha:
            self.publish("current.bgrx", pixels)
            self.last = sha
        # macOS Python monotonic uses mach_absolute_time. The plugin and the
        # analysis timeline use CLOCK_MONOTONIC, with a different epoch.
        record = dict(category="HYBRID", plane="A1", frame=frame,
                      monotonic_us=time.monotonic_ns() // 1000, sha256=sha)
        self.publish("current.json", json.dumps(record).encode())
        self.frames.append({**record, "host_us": mono_us(), "different": different})
        if self.saved is not None and len(self.saved) < self.limit and sha not in self.saved:
            with (self.output / f"live-{frame:06}.bgrx").open("xb") as stream:
                stream.write(pixels)
            self.saved.add(sha)

    def close(self):
        self.clear()
        save(self.output / "published.json", self.frames)


def graphics_timeline(output, origin):
    """Same host clock as lifecycle, truncated to milliseconds in exec.so."""
    events = []
    apis = board.EGL_APIS + board.GL_APIS
    regions = set()
    def at(ms, name, **details):
        events.append(dict(us=int(ms)*1000-origin, precision_us=1000, name=name, **details))
    if (output/"matches").is_file():
        with (output/"matches").open() as stream:
            for line in stream:
                parts = line.split()
                if not parts:
                    continue
                if parts[0] == "api":
                    index, known, count, first, last = map(int, parts[1:])
                    if known and count:
                        at(first, "api.first." + apis[index], entries=count)
                        if count > 1:
                            at(last, "api.last." + apis[index], entries=count)
                elif parts[0] == "fbo":
                    checks, complete, first, errors = map(int, parts[1:])
                    if checks and first:
                        at(first, "api.fbo.check", checks=checks, complete=complete, errors=errors)
                elif parts[0] == "sample" and parts[1] not in regions:
                    regions.add(parts[1])
                    at(parts[2], "observer.first." + board.HMI_REGIONS[int(parts[1])][0])
                elif parts[0] == "label":
                    at(parts[2], "string.read", text=board.HMI_LABELS[int(parts[1])])
    if (output/"qemu.log").is_file():
        with (output/"qemu.log").open(errors="replace") as stream:
            for line in stream:
                if m := re.fullmatch(r"APL pipeline draw (\d+) ctx=([a-f0-9]+) topo=(\d+)\n", line):
                    events.append(dict(us=int(m[1])-origin, name="gpu.primitive",
                                       context=int(m[2], 16), topology=int(m[3])))
    return events


def display_trace(output, origin):
    """Keep DMA evidence tied to the exact latch. Never infer time from vblank counts."""
    events, pending, last = [], {}, {}
    sequence = Counter()
    failures = []
    numeric = re.compile(r"([\w.]+)=([0-9a-f]+(?:/\d+)?)\b")
    bases = {"ctx", "ppgtt", "ggtt", "target", "scan", "vs", "ps", "dst", "live",
             "nan_xyzw", "cookie", "band", "iova", "irq", "dma_crc", "video_crc", "status"}
    with (output / "qemu.log").open(errors="replace") as stream:
        for line in stream:
            if line.startswith("APL scan ticks="):
                last = {key: int(value) for key, value in numeric.findall(line)}
                continue
            if line.startswith("APL proof "):
                name = "gpu.proof"
            elif line.startswith("APL present "):
                name = "gpu.present"
            elif line.startswith("APL scan scan-"):
                name = "gpu.scan"
            elif line.startswith("APL EU complete #"):
                name = "gpu.eu"
            elif line.startswith("KSS instruments "):
                name = "kss.instruments"
            elif line.startswith("APL CSI start "):
                name = "csi.start"
            elif line.startswith("APL CSI frame="):
                name = "csi.dma"
            elif line.startswith("APL CSI late "):
                name = "csi.late"
            elif line.startswith(("APL CSI asserted ", "APL CSI ack ", "APL CSI is_ack ")):
                name = "csi." + line.split()[2]
            else:
                continue
            data = {k: v if k == "dma" else int(v, 16 if k in bases else 10)
                    for k, v in numeric.findall(line)}
            if name.startswith("csi."):
                data["us"] = data.pop("host_us")
                if "tsc" in data:
                    data["device_tsc"] = data.pop("tsc")
            key = data.get("tick"), data.get("frame")
            if name == "gpu.proof":
                if key in pending:
                    failures.append(f"Duplicate proof at {key}")
                pending[key] = data
                continue
            if "us" not in data:
                continue
            data["us"] -= origin
            if name == "gpu.present" and key in pending:
                proof = pending.pop(key)
                # Another BO may finish rendering before this one is latched.
                proof["valid"] = (proof.get("dma") == "1350/1350" and
                                  proof.get("target") is not None and proof["target"] == proof.get("scan") and
                                  proof.get("ggtt") == data.get("live") and 0 < proof["draws"] <= data["draws"]
                                  and proof.get("pending") == proof.get("resets") == 0)
                sequence["gpu.proof"] += 1
                events.append(dict(name="gpu.proof", n=sequence["gpu.proof"], us=data["us"],
                                   clock_source="matching_latch", **proof))
            if name == "gpu.scan":
                data["file"] = line.split()[2]
            if name == "gpu.eu":
                data["draw"] = int(line.split()[3][1:])
                data["indices"] = data.pop("n", 0)
            sequence[name] += 1
            events.append(dict(name=name, n=sequence[name], **data))
    if pending:
        failures.append(f"{len(pending)} proofs without matching latch")
    return events, last, failures


def render_report(output, events, totals, last, problems, seconds, *, continuous_proof=False):
    """Judge one cold start independently of the display refresh counter."""
    failures = list(problems)
    log = (output / "console").read_text(errors="replace")
    faults = json.loads((output / "exceptions.json").read_text())
    planes = json.loads((output / "planes.json").read_text())
    end = next((e["us"] for e in events if e["name"] == "observation.end"), None)
    complete = end is not None
    if end is None:
        failures.append("No observation end")
        # Preserve positive evidence preceding an interruption, without
        # treating an aborted interval as a completed run.
        end = max((e["us"] for e in events), default=0)
    selected, trailing = {}, Counter()
    for e in events:
        if 0 <= e["us"] <= end:
            selected.setdefault(e["name"], []).append(e)
        elif e["us"] > end:
            trailing[e["name"]] += 1
    def count(name):
        summary = totals.get(name, {})
        if (summary.get("last_us") or 0) <= end:
            return summary.get("count", 0)
        return max((e["n"] for e in selected.get(name, [])), default=0)
    def series(seq):
        times = [e["us"] for e in seq]
        if len(times) < 2:
            return dict(count=len(times), span_us=0)
        gaps = [b-a for a, b in zip(times, times[1:])]
        span = times[-1] - times[0]
        return dict(count=len(times), first_us=times[0], last_us=times[-1], span_us=span,
                    median_gap_us=statistics.median(gaps), max_gap_us=max(gaps),
                    tail_us=end-times[-1], hz=round(len(gaps)*1e6/span, 6) if span else 0)
    def require_progress(name, row):
        if row["count"] < 2 or row["span_us"] < seconds*1000000:
            failures.append(f"{name} did not cover {seconds}s")
        elif max(row["max_gap_us"], row["tail_us"]) > 2500000:
            failures.append(f"{name} stopped advancing for more than 2.5s")
    statuses = {}
    for start, result, ok in (("render.frame", "render.result", 0),
                              ("esel.swap.request", "esel.swap.result", 1),
                              ("swap.args", "swap.result", 1)):
        rows = selected.get(result, [])
        valid = sum(e.get("rax") == ok for e in rows)
        statuses[result] = dict(started=count(start), returned=count(result), sampled=len(rows), ok=valid)
        if not (valid and len(rows) == valid == count(result) and 0 <= count(start)-valid <= 1):
            failures.append(f"Incomplete or failed calls at {result}")
        require_progress(result, series(rows))
    render_counts = [v["returned"] for v in statuses.values()]
    if max(render_counts) - min(render_counts) > 1:
        failures.append("Render and swap counters diverged")
    drm = selected.get("drm.atomic.result", [])
    if (not drm or any(e.get("rax") != 0 for e in drm) or
            len(drm) != count("drm.atomic.result") or abs(len(drm)-render_counts[0]) > 1):
        failures.append("Missing, partially sampled or unsuccessful DRM commit")
    binds = selected.get("egl.bind.result", [])
    if (not binds or len(binds) != count("egl.bind.result") or any(e.get("rax") != 1 for e in binds)
            or count("egl.rollback") or count("esel.update_error")):
        failures.append("EGL binding failed, rolled back or ESEL update error")
    if faults or count("alive.failed") or any(selected.get(k) for k in (
            "timeout.hmi.log", "timeout.runtime.log", "reset.hmi.log")) or re.search(
            r"Alive response from 'hmi' missing|'hmi' failed to start-up|GPU HANG", log, re.I):
        failures.append("Task exception, watchdog failure or GPU hang")
    if any(v["mismatches"] for v in totals.values()):
        failures.append("Probe identity mismatch")
    if not last or any(last.get(k) != 0 for k in ("pending", "resets", "invalid", "errors")):
        failures.append("Missing scan counters, unsupported, reset or invalid GPU operation")
    if not planes or planes[-1][1].get("planeEnables") != ["A1"] or any(
            p.get("blockedMask") for _, p in planes) or not planes[-1][1].get("different"):
        failures.append("A1 inactive or blocked")
    pres = selected.get("gpu.present", [])
    visible = [e for e in pres if e["different"] and e["draws"] and e["fragments"]]
    if (len(pres) + trailing["gpu.present"] != last.get("latches") or any(e["latch"] != i or e["pending"] or e["resets"]
            for i, e in enumerate(pres, 1))):
        failures.append("Incomplete latch series or failed GPU work")
    if visible and pres[-len(visible):] != visible:
        failures.append("A1 lost detail")
    advancing = visible[:1]
    for previous, current in zip(visible, visible[1:]):
        if current["draws"] < previous["draws"] or current["fragments"] < previous["fragments"]:
            failures.append("GPU counters regressed")
            break
        if current["draws"] > previous["draws"] and current["fragments"] > previous["fragments"]:
            advancing.append(current)
    work = series(advancing)
    require_progress("GPU draws and fragments", work)
    proof = selected.get("gpu.proof", [])
    good = [e for e in proof if e["valid"]]
    if len(good) < 2 or len(good) != len(proof) or len({e["draws"] for e in good}) < 2:
        failures.append("Missing or inconsistent DMA/CRC evidence for two completed submissions")
    verified = series([e for e in good if e["draws"]])
    if continuous_proof:
        require_progress("DMA/CRC", verified)
    if not any(k.startswith("draw.") and count(k) for k in totals):
        failures.append("No firmware draw request")
    a1 = series(visible)
    require_progress("A1", a1)
    return dict(category="HYBRID", clock="CLOCK_MONOTONIC", requested_s=seconds, complete=complete,
                passed=not failures, failures=failures, task_exceptions=faults,
                calls=statuses, esel=series(selected.get("esel.swap.result", [])),
                a1=a1, work=work, last_latch=pres[-1] if pres else None, scan=last,
                dma=verified, unique_crc=len({e["scan"] for e in good}),
                egl_rollback=count("egl.rollback"), update_error=count("esel.update_error"),
                dma_crc_ok=len(good), dma_crc_total=len(proof), drm_sampled=len(drm),
                drm_total=count("drm.atomic.result"), alive_failed=count("alive.failed"),
                audio_timeout=bool(selected.get("timeout.audio.log")),
                vblank_timeout=log.count("vblank timeout"), atomic_errors=log.count("Atomic update failure"))


def capture_report(output, origin, events, totals, seconds=0):
    """Follow a live annotation from its producer to the two SW0088 decoders."""
    offered = json.loads((output / "cluster-source.json").read_text())
    end = next((e["us"] for e in events if e["name"] == "observation.end"), None)
    if end is None:
        return dict(passed=False, complete=False, failures=["No observation end"])
    problems = Counter()
    accepted = [s for s in offered if s["sent_us"] <= origin + end]
    source = {s["frame"]: s for s in accepted}
    video = json.loads((output / "run.json").read_text())["options"].get("csi_video") == "True"
    rasters, captures = Counter(), set()
    rendered, textures, uploads = {}, {}, {}
    legacy_depth, legacy_call = 0, None
    video_calls = video_returns = migrated = ordered = wrapper_success = cached = 0
    if not accepted or len({s.get("instance") for s in accepted}) != 1 or not accepted[0].get("instance"):
        problems["missing or inconsistent P3853 publisher"] += 1
    if any(b["frame"] <= a["frame"] or b["host_us"] < a["host_us"] for a, b in zip(accepted, accepted[1:])):
        problems["source sequence regressed"] += 1
    counters = ("video.dm", "video.dm.counter", "video.hmi", "video.hmi.counter")
    probes = ("lvds.raster", "lvds.texture", "lvds.upload", "lvds.upload.return") if video else ()
    if video and "lvds.texture.result" in totals:
        probes += ("lvds.texture.result",)
    for key in ("ipu.get.result", "ipu.frame", *counters, *probes):
        if sum(e["name"] == key for e in events) != totals.get(key, {}).get("count"):
            problems[f"incomplete sampling at {key}"] += 1
    latest, mapping, records = {}, {}, []
    starts, dma_times, delivery, latency = [], [], [], []
    cookie, dequeued, current = None, None, None
    previous, valid_dma, consumed = 0, 0, 0
    for e in events:
        name, us = e["name"], e["us"]
        if us > end:
            break
        if name == "csi.start":
            # The guest can reuse the same cookie and virtual address across
            # starts. No completion from a previous stream proves freshness.
            if cookie is not None:
                problems["restart during dequeue"] += 1
            latest.clear()
            rendered.clear()
            textures.clear()
            uploads.clear()
            legacy_depth, legacy_call = 0, None
            cookie, dequeued, current = None, None, None
            starts.append(us)
        elif name == "csi.dma":
            dma_times.append(us)
            seq = e["seq"]
            s = source.get(seq)
            verified = False
            if (not starts or not s or e["frame"] != len(dma_times) or seq <= previous or
                    not origin + starts[-1] <= s["host_us"] <= s["sent_us"] <= origin + us or
                    origin + us - s["host_us"] > 2500000 or e["bytes"] != 1920*722*4 or
                    e["faults"] or e["invalid"] or not e["cookie"] or e["band"] != s["crc32"] or
                    e["dma_crc"] != s.get("bgrx_crc32" if e["bgrx"] else "crc32")):
                problems["unverified DMA"] += 1
            elif (e.get("video_id", 0) != (s.get("video_id") if video else 0)
                  or e.get("video_crc", 0) != (s.get("video_crc32") if video else 0)
                  or e.get("video_bytes", 0) != (CSI_RASTER if e.get("video_id") else 0)
                  or (video and bool(s.get("video_sha256")) != bool(e.get("video_id")))
                  or (e.get("video_id") and (s.get("video_frame") != seq or not e["bgrx"]
                      or not s.get("video_capture") or not 0 < s.get("video_host_us", 0) <= s["host_us"]))):
                problems["unverified video raster"] += 1
            else:
                valid_dma += 1
                verified = True
                if e.get("video_id"):
                    rasters[s["video_sha256"]] += 1
                    captures.add(s["video_capture"])
                    cached += s["video_host_us"] < origin + starts[-1]
            previous = seq
            if cookie == e["cookie"]:
                problems["buffer reused during dequeue"] += 1
            va = mapping.get((len(starts), e["cookie"]))
            if va:
                rendered.pop(va, None)
            latest[e["cookie"]] = e if verified else None
        elif name == "ipu.get.result" and e["rax"]:
            if cookie is not None:
                problems["overlapping dequeue"] += 1
            cookie = e["rax"]
            dequeued = latest.pop(cookie, None)
            if not dequeued:
                problems["no fresh DMA before dequeue"] += 1
        elif name == "ipu.frame":
            d = dequeued
            current = dict(n=e["n"], us=us, cookie=cookie, va=e["rsi"])
            records.append(current)
            if not d or e["rdx"] != 722 or e["r8"] != 7680 or not e["rsi"]:
                problems["unmatched frame or geometry"] += 1
            else:
                current.update(seq=d["seq"], dma_us=d["us"])
                rendered.pop(e["rsi"], None)
                if d.get("video_id"):
                    current.update(video_id=d["video_id"], video_crc=d["video_crc"],
                                   fresh=source[d["seq"]]["video_host_us"] >= origin + starts[-1])
                    rendered[e["rsi"]] = current
                if mapping.setdefault((len(starts), cookie), e["rsi"]) != e["rsi"]:
                    problems["buffer remapped during capture"] += 1
                consumed += 1
            cookie, dequeued = None, None
        elif name == "lvds.raster" and video:
            row = rendered.get(e.get("rsi"))
            if row and (e.get("rdx"), e.get("r8"), e.get("r9")) == (row["cookie"], 1920, 722):
                row["raster_us"] = us
        elif name == "lvds.texture" and video:
            sp = e.get("rsp")
            row = rendered.get(e.get("rdx"))
            if sp:
                textures.pop(sp, None)
                if (row and "raster_us" in row and e.get("r11") == 0x11f6323 and e.get("r9") == 1920):
                    textures[sp] = row
                    row["texture_us"] = us
        elif name == "lvds.upload" and video:
            # SW0088 also uses this site for glyphs. The wrapper saves 0x70
            # bytes including its return PC, registers and GL arguments.
            sp = e.get("rsp")
            row = rendered.get(e.get("r12"))
            if not (row and "raster_us" in row and e.get("r11") == 0x17c3200 and
                    (e.get("r8"), e.get("r9"), e.get("rax")) == (1920, 722, 0x1401)):
                row = None
            if sp:
                uploads.pop(sp, None)
                if row and textures.get(sp + 0x70) is row:
                    uploads[sp] = (row, e["cpu"])
            elif "rsp" not in e:
                legacy_call = row if not legacy_depth else None
                legacy_depth += 1
            if row:
                row["upload_us"] = us
                video_calls += 1
        elif name == "lvds.upload.return" and video:
            # The same guest thread can migrate to another vCPU in the call.
            # R12 is callee-saved. This void GL return proves no GL status.
            pending = uploads.pop(e.get("rsp"), None)
            if pending:
                row, cpu = pending
                if row is rendered.get(e.get("r12")):
                    row["upload_return_us"] = us
                    video_returns += 1
                    migrated += cpu != e["cpu"]
            elif "rsp" not in e and legacy_depth:
                legacy_depth -= 1
                if legacy_call and legacy_call is rendered.get(legacy_call["va"]):
                    legacy_call["ordered_return_us"] = us
                    ordered += 1
                legacy_call = None
        elif name == "lvds.texture.result" and video:
            row = textures.pop(e.get("rsp"), None)
            if (row and row is rendered.get(row["va"]) and e.get("rax") is not None
                    and row.get("upload_return_us", -1) >= row["texture_us"]):
                row.update(wrapper_us=us, wrapper_result=e["rax"] & 0xff)
                wrapper_success += row["wrapper_result"] == 1
        elif name in counters:
            if current is None or name in current:
                problems["orphan or duplicate decoder event"] += 1
            else:
                current[name] = e["rax"]
                current["last_us"] = us
    with_bands = fresh_uploads = 0
    for row in records:
        s = source.get(row.get("seq"))
        if s and all(row.get("video."+k) == 1 and row.get("video."+k+".counter") == s.get(k+"_counter")
                     for k in ("dm", "hmi")):
            row["bands_valid"] = True
            delivery.append(row["last_us"])
            with_bands += bool(row.get("video_id"))
            fresh_uploads += bool(row.get("fresh") and row.get("wrapper_result") == 1)
            latency.append(origin + row["last_us"] - s["host_us"])
        else:
            problems["missing or mismatched DM/HMI pair"] += 1
    def span(times):
        if not times:
            return dict(count=0, span_us=0)
        return dict(count=len(times), first_us=times[0], last_us=times[-1],
                    span_us=times[-1]-times[0], tail_us=end-times[-1],
                    max_gap_us=max((b-a for a, b in zip(times, times[1:])), default=0))
    progress = dict(producer=span([s["host_us"]-origin for s in accepted]),
                    dma=span(dma_times), decoded=span(delivery))
    for key, row in progress.items():
        if (row["count"] < 2 or row["span_us"] < seconds*1000000 or
                max(row["tail_us"], row["max_gap_us"]) > 2500000):
            problems[f"insufficient progress at {key}"] += 1
    annotations_passed = not problems
    if video and not fresh_uploads:
        problems["no complete raster and guest upload evidence"] += 1
    return dict(category="HYBRID", clock="CLOCK_MONOTONIC", requested_s=seconds,
                passed=not problems, complete=True, failures=dict(problems), starts=len(starts),
                annotations_passed=annotations_passed,
                verified_dma=valid_dma, unconsumed_dma=len(dma_times)-consumed,
                video_requested=video, video_dma=sum(rasters.values()), raster_counts=rasters,
                video_with_valid_bands=with_bands, video_captures=len(captures),
                video_cached_before_start=cached, video_upload_calls=video_calls,
                video_upload_returns=video_returns, video_migrated_returns=migrated,
                video_ordered_candidates=ordered, video_wrapper_success=wrapper_success,
                video_fresh_with_bands_and_wrapper=fresh_uploads,
                open_dequeue=cookie, median_latency_us=statistics.median(latency) if latency else None,
                max_latency_us=max(latency, default=None), **progress, records=records)


def rgb_overlap(source, control, screen):
    """Count registered nonblack source pixels, discounting the pre-command A1."""
    def rgb(buf):
        if len(buf) != CSI_RASTER:
            raise ValueError("Invalid A1 or BrowserFpk dimensions")
        values = array("I", buf)
        if sys.byteorder != "little":
            values.byteswap()
        return values
    src, before, now = map(rgb, (source, control, screen))
    active = same = old = 0
    rows, cols, colors = set(), set(), set()
    for i, pixel in enumerate(src):
        pixel &= 0xffffff
        if not pixel:
            continue
        active += 1
        if before[i] & 0xffffff == pixel:
            old += 1
        elif now[i] & 0xffffff == pixel:
            same += 1
            rows.add(i // 1920)
            cols.add(i % 1920)
            if len(colors) < 4096:
                colors.add(pixel)
    # This is an acceptance threshold for the lab, not a firmware constant.
    passed = (same >= 500 and 2 * same >= active and min(len(rows), len(cols)) >= 20
              and len(colors) >= 8)
    return dict(passed=passed, nonblack=active, newly_exact=same, control_exact=old,
                rows=len(rows), columns=len(cols), distinct_rgb_capped=len(colors))


def composite_report(output, origin, events, capture, cycles=0):
    """Require a fresh P3853 upload, the media branch and visible A1 pixels per Audio request."""
    end = next((e["us"] for e in events if e["name"] == "observation.end"), None)
    if end is None or not (output / "published.json").is_file():
        return dict(passed=False, failures=["Incomplete live observation"], activations=[])
    events = [e for e in events if 0 <= e["us"] <= end]
    recorded = json.loads((output / "published.json").read_text())
    sources = json.loads((output / "cluster-source.json").read_text())
    source = {s["frame"]: s for s in sources if s["sent_us"] <= origin + end}
    failures, activations = [], []
    if not source or len({s.get("instance") for s in source.values()}) != 1:
        failures.append("No unique live publisher")
    # Retain hashes of the raw captures only. Repeated publications of an
    # identical image are tied to the current latch, not its first appearance.
    rasters = {}
    for pattern in ("csi-*.bgrx", "input-*.bgrx"):
        for path in output.glob(pattern):
            if path.stat().st_size == CSI_RASTER:
                rasters.setdefault(digest(path), path)
    planes, latches = {}, []
    proofs = {(e["frame"], e["tick"]): e for e in events if e["name"] == "gpu.proof"}
    present = [e for e in events if e["name"] == "gpu.present"]
    index = 0
    for row in recorded:
        us = row["host_us"] - origin
        frame, sha = row["frame"], row["sha256"]
        if not (0 <= us <= end and row.get("plane") == "A1" and row.get("different")):
            continue
        path = output / f"live-{frame:06}.bgrx"
        if path.is_file() and path.stat().st_size == CSI_RASTER and sha not in planes:
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() == sha:
                planes[sha] = (path, zlib.crc32(raw))
        while index < len(present) and present[index]["frame"] <= frame and present[index]["us"] <= us:
            index += 1
        if not index or sha not in planes:
            continue
        latch = present[index-1]
        proof = proofs.get((latch["frame"], latch["tick"]))
        if (proof and proof["valid"] and proof["target"] == proof["scan"] == planes[sha][1]
                and proof["dma"] == "1350/1350" and us - proof["us"] <= 2500000):
            latches.append(dict(us=proof["us"], published_us=us, latch=latch["latch"],
                                latch_frame=latch["frame"], publication_frame=frame,
                                sha256=sha, crc32=proof["scan"], file=planes[sha][0].name))
    requests = [e for e in events if e["name"] == "sync.display"]
    contexts = [e for e in events if e["name"] == "cluster.context"]
    gates = {e["n"]: e for e in events if e["name"] == "media.visibility.gates"}
    sequence = [e["rsi"] for e in requests]
    if cycles and sequence != [32, 176] * cycles:
        failures.append(f"Expected {cycles} Audio/cluster cycles, observed {sequence}")
    def uart_times(window, audio):
        found = {}
        for side, home in (("MMI", 176), ("J285", 177)):
            context, focus = (32, 8) if audio else (home, 1)
            pattern = re.compile(rf"{side} UART sampled\s+state 3 context {context} view \d+ focus {focus}")
            found[side] = next((e["us"] for e in window if pattern.fullmatch(e["name"])), None)
        return found
    for i, request in enumerate(requests):
        if request.get("rsi") != 32:
            continue
        start = request["us"]
        stop = requests[i+1]["us"] if i+1 < len(requests) else end+1
        within = [e for e in events if start <= e["us"] < stop]
        context = next((e["us"] for e in within if e["name"] == "cluster.context" and e["rsi"] == 32), None)
        visibility = [e for e in within if e["name"] == "media.visibility.result"]
        visible = []
        for e in visibility:
            g = gates.get(e["n"])
            if (e["rcx"] == 1 and g and start <= g["us"] <= e["us"] and
                    (g["rdi"], g["rsi"], g["rdx"], g["rax"]) == (4, 4, 1, 1)):
                visible.append(e["us"])
        uart = uart_times(within, True)
        previous = next((e for e in reversed(contexts) if e["us"] < start), None)
        control = next((x for x in reversed(latches) if previous and previous["rsi"] == 177
                        and previous["us"] <= x["us"] and start - x["us"] <= 2500000
                        and x["published_us"] < start), None)
        uploads = {}
        for item in capture.get("records", []):
            s = source.get(item.get("seq"))
            if not (s and item.get("fresh") and item.get("bands_valid") and item.get("wrapper_result") == 1
                    and s.get("instance") and s.get("video_source") == "BrowserFpk"
                    and s.get("video_screen") not in (None, "", "ENTERTAINMENT_FPK_INIT")
                    and s.get("video_sha256") in rasters and s["video_host_us"] >= origin + start
                    and start <= item["dma_us"] <= item["wrapper_us"] < stop):
                continue
            uploads.setdefault(s["video_sha256"], []).append((item, s))
        matches = []
        outcome = dict(request_us=start, until_us=stop-1, context_us=context, uart_us=uart,
                       visible_us=visible[:1], control=control, uploaded_rasters=len(uploads), matches=matches)
        activations.append(outcome)
        if context is not None and visible and control and all(u is not None for u in uart.values()):
            ready = max(context, visible[0], *uart.values())
            for sha, candidates in uploads.items():
                pixels = rasters[sha].read_bytes()
                crc = zlib.crc32(pixels)
                tested = set()
                for a1 in latches:
                    if not (ready <= a1["us"] <= a1["published_us"] < stop) or a1["sha256"] in tested:
                        continue
                    if (next(e["rsi"] for e in reversed(contexts) if e["us"] <= a1["us"]) != 32
                            or next(e["us"] for e in reversed(visibility) if e["us"] <= a1["us"]) not in visible):
                        continue
                    sample = next(((item, s) for item, s in reversed(candidates)
                                   if 0 <= a1["us"] - item["wrapper_us"] <= 2500000
                                   and item["video_crc"] == crc == s["video_crc32"]), None)
                    if not sample:
                        continue
                    tested.add(a1["sha256"])
                    overlap = rgb_overlap(pixels, (output/control["file"]).read_bytes(),
                                          (output/a1["file"]).read_bytes())
                    if overlap["passed"]:
                        item, s = sample
                        matches.append(dict(a1=a1, source_sha256=sha, source_crc32=crc, source_file=rasters[sha].name,
                                            seq=item["seq"], screen=s["video_screen"], dma_us=item["dma_us"],
                                            wrapper_us=item["wrapper_us"], pixels=overlap))
                        break
        if not matches:
            failures.append(f"No verified Audio composition after {start} us")
        # A return must be confirmed by both endpoints and the actual A1
        # image. This test assumes unchanged instrument inputs during a cycle.
        if i+1 < len(requests) and requests[i+1]["rsi"] == 176:
            limit = requests[i+2]["us"] if i+2 < len(requests) else end+1
            home = [e for e in events if stop <= e["us"] < limit]
            home_context = next((e["us"] for e in home if e["name"] == "cluster.context" and e["rsi"] == 177), None)
            home_uart = uart_times(home, False)
            restored = None
            if control and home_context is not None and all(u is not None for u in home_uart.values()):
                earliest = max(home_context, *home_uart.values())
                restored = next((x for x in latches if earliest <= x["us"] <= x["published_us"] < limit
                                 and x["sha256"] == control["sha256"]), None)
            outcome["return_home"] = dict(request_us=stop, context_us=home_context, uart_us=home_uart,
                                          restored=restored)
            if cycles and not restored:
                failures.append(f"No verified return to cluster after {stop} us")
    if not activations:
        failures.append("No Audio request")
    return dict(category="HYBRID", clock="CLOCK_MONOTONIC", passed=not failures, failures=failures,
                matched_publications=len(latches), requested_cycles=cycles, sequence=sequence,
                completed_cycles=sum(bool(a["matches"] and a.get("return_home", {}).get("restored"))
                                     for a in activations), activations=activations)


def summarize(output, seconds=0):
    entries = json.loads((output / "sites.json").read_text())
    origin, events, totals = decode(output / "lifecycle.trace", entries)
    events.extend(graphics_timeline(output, origin))
    display, counters, problems = display_trace(output, origin)
    events.extend(display)
    if (output / "vehicle.json").exists():
        for row in json.loads((output / "vehicle.json").read_text()):
            events.append(dict(us=row.pop("host_us")-origin, **row))
    host = json.loads((output / "host.json").read_text())
    for t, name in host:
        events.append(dict(us=t-origin, name=name))
    events.sort(key=lambda e: e["us"])
    save(output / "timeline.json", events)
    save(output / "totals.json", totals)
    settings = json.loads((output / "run.json").read_text())["options"]
    if settings.get("csi_input") == "live" and (output / "cluster-source.json").exists():
        capture = capture_report(output, origin, events, totals, seconds)
        save(output / "capture.json", capture)
        print("CSI continuity", capture["passed"], capture.get("decoded"), capture["failures"])
        if settings.get("csi_video") == settings.get("record_changes") == "True":
            composite = composite_report(output, origin, events, capture, int(settings.get("require_cycles", 0)))
            save(output / "composite.json", composite)
            print("Audio composition", composite["passed"], composite["failures"])
    if (output / "exceptions.json").exists():
        metrics = render_report(output, events, totals, counters, problems, seconds, continuous_proof=True)
        save(output / "rendering.json", metrics)
        print("A1 continuity", metrics["passed"], metrics["a1"], metrics["failures"])
    print("Elapsed seconds from plugin init (host CLOCK_MONOTONIC)")
    for event in events:
        if event.get("n", 1) == 1:
            values = " ".join(f"{k}={v:#x}" if isinstance(v, int) else f"{k}={v}"
                              for k, v in event.items() if k not in ("us","cpu","n","name"))
            name = event["name"]
            n = totals.get(name, {}).get("count", 1)
            print(f"{event['us']/1e6:10.6f}  {name:26} {n:7d}  {values}")
    for name in ("program.link", "driver.link", "program.use", "egl.bind.result",
                 "egl.detach.result", "egl.status", "gl.error.store", "render.result", "swap.result"):
        samples = [e for e in events if e["name"] == name]
        field = "rdi" if name in ("program.use","egl.status") else "rsi" if name == "gl.error.store" else "rax"
        counts = Counter(None if e[field] is None else e[field] & 0xffffffff for e in samples)
        print(f"{name:24} {len(samples)}/{totals[name]['count']} sampled {dict(counts)}")
    print("Mismatched sites", [name for name, row in totals.items() if row["mismatches"]])
    print("Unreadable register samples", sum(None in e.values() for e in events))


def device_options(command, prefix, options):
    i, = (i for i, arg in enumerate(command) if str(arg).startswith(prefix + ","))
    command[i] += "," + options


def gpu_options(command, args):
    if args.ub940:
        if args.synthetic:
            command.extend(["-device", "apollo-i2c0,addr=16.0,multifunction=on",
                            "-device", "apollo-i2c1,addr=16.1,multifunction=on"])
        device_options(command, "apollo-i2c1", f"x-ub940=on,x-lvds-lock-ms={args.lvds_lock_ms}")
        if args.lvds_gsi23:
            device_options(command, "apollo-i2c1", f"x-lvds-gsi23=on,x-lvds-irq-us={args.lvds_irq_us}")
        if args.analog_irq_us:
            device_options(command, "apollo-i2c0", f"x-analog-gsi22=on,x-analog-irq-us={args.analog_irq_us}")
    if args.ipu:
        command.extend(["-device", "apollo-ipu4,addr=03.0" + (",x-csi-input=on" if args.csi_input else "")])
        if args.ipu_gsi21:
            device_options(command, "apollo-ipu4", "x-ipu-gsi21=on")
        if args.csi_bgrx:
            device_options(command, "apollo-ipu4", "x-csi-bgrx=on")
        if args.csi_video:
            device_options(command, "apollo-ipu4", "x-csi-video=on")
    if args.gt_port:
        device_options(command, "apollo-500", "x-gt-port=on")
    if args.pipeline:
        device_options(command, "apollo-500", "x-pipeline-trace=on")
    if args.rect:
        device_options(command, "apollo-500", "x-gen9-rect=on")
    if args.eu:
        device_options(command, "apollo-500", "x-gen9-eu=on")
    if args.raster_workers:
        device_options(command, "apollo-500", f"x-raster-workers={args.raster_workers}")
    if args.rcs_slice_us:
        device_options(command, "apollo-500", f"x-rcs-slice-us={args.rcs_slice_us}")
    if args.rcs_resume_us is not None:
        device_options(command, "apollo-500", f"x-rcs-resume-us={args.rcs_resume_us}")
    if args.verify_plane:
        device_options(command, "apollo-500", "x-verify-plane=on")
    if args.inspect_batch:
        device_options(command, "apollo-500", "x-inspect-batch=on")


def driver_kernel(name, digest):
    """A short GPU program captured from your own firmware. It is not distributed here."""
    path = board.LOCAL / "j285/kernels" / f"{name}.bin"
    code = path.read_bytes()
    if hashlib.sha256(code).hexdigest() != digest:
        raise ValueError(f"Unexpected GPU program {path}")
    return struct.unpack(f"<{len(code)//4}I", code)


def rectangle_fixture(q, submit, enabled):
    """Test RECTLIST, PPGTT, plane byte order, tile boundaries and rejection."""
    def put(addr, block):
        q(f"write {addr:#x} {len(block)} 0x{block.hex()}")

    def ints(addr, *values):
        put(addr, struct.pack(f"<{len(values)}I", *values))

    for parent, child in ((0x10000, 0x11000), (0x11000, 0x12000), (0x12000, 0x13000)):
        q(f"writeq {parent:#x} {child+3:#x}")
    for page in range(0x20, 0x50):
        q(f"writeq {0x13000+page*8:#x} {page*4096+3:#x}")
    q("writel 0x20cc 0x10000")
    q("writel 0x20c4 0")
    # Distinct constant channels exercise the BGR render target. The rectangle
    # crosses both a 512-byte row boundary and an eight-row tile boundary.
    program = driver_kernel("fill", "b892c616e9a58dea8784f8ae70e44537ac1f81cb7d298db4b761e44e49b0d6af")
    ints(0x21000, *program)
    ints(0x20040,0x23a5e000,0x06000000,(15<<16)|255,1023,0,0,0,0x09770000,0x30000,*([0]*7))
    vertices = [(132,10),(126,10),(126,6)]
    put(0x22000, b"".join(struct.pack("<8f",x,y,1,1,1,0.5,0,1) for x,y in vertices))
    state = [
        0x61010011,1,0,0,0x20001,0,0x23001,0,1,0,0x21001,0,1,1,1,1,0,0,0,
        0x79190002,0x24808,0,0x1000,
        0x78080003,0x64020,0x22000,0,96,
        0x78090007,0x02000000,0x22220000,0x02000000,0x11110000,0x02000000,0x11110000,
        0x02000010,0x11110000,
        0x78100007,0,0,0,0,0,0x800,0,0x10000,
        0x7820000a,0,0,0x84000000,0,0,0x1f800002,0x20000,0,0,0,0,
        0x78470001,0xffff0003,1,0x79000002,0,0x3fff3fff,0,0x784b0000,15]
    draw = [0x7b000005,0,3,0,1,0,0]
    head = submit(state+draw, desc=0x1019)
    errors = 0
    for y in range(5,11):
        for x in range(125,133):
            addr = 0x30000 + (y//8*2+x//128)*4096 + (y%8)*512 + (x%128)*4
            actual = q(f"readl {addr:#x}")
            inside = enabled and 126 <= x < 132 and 6 <= y < 10
            errors += (actual & 0xffffff) != (0xff8000 if inside else 0)
    print(f"RECTLIST X-tile ring={head} bad pixels={errors}/48")
    if errors or (enabled and head != (4*((len(state+draw)+1)&~1),0)) or (
            not enabled and head[1] != 0x20008):
        raise RuntimeError("RECTLIST color or completion mismatch")
    ints(0x21000, 0xffffffff)
    if submit(state+draw, desc=0x1019)[1] != 0x20008:
        raise RuntimeError("Unexpected kernel accepted")
    print("Unknown PS left pending")


def atlas_fixture(q, submit):
    """Unscaled uploads across Y0 columns and tile boundaries."""
    def put(addr, block):
        q(f"write {addr:#x} {len(block)} 0x{block.hex()}")

    def ints(addr, *values):
        put(addr, struct.pack(f"<{len(values)}I", *values))

    # Nonzero padding and an asymmetric pattern detect row and origin errors.
    width, height, pitch = 28, 30, 64
    left, top = 111, 47
    src = bytes((x + 31*y) % 251 if x < width else 0xfe for y in range(height) for x in range(pitch))
    put(0x25000, src)
    expected = bytearray([0xa5]) * (256*128)
    for i in range(0, len(expected), 4096):
        put(0x30000+i, expected[i:i+4096])
    for y in range(top, top+height):
        for x in range(left, left+width):
            tile = 2*(y//32) + x//128
            offset = 512*((x%128)//16) + 16*(y%32) + x%16
            expected[tile*4096 + offset] = src[(y-top)*pitch + x-left]
    ints(0x20040,0x2501c000,0x08000000,0x1d001b,63,0,0,0,0x09770000,0x25000,*([0]*7))
    ints(0x20080,0x2501f000,0x06000000,0x7f00ff,255,0,0,0,0x09770000,0x30000,*([0]*7))
    ints(0x21000, *driver_kernel("copy", "75c93be1f168c479baf2e81f4e033deddeda18ca82bcd8176b9d0ff18a473839"))
    put(0x22000, b"".join(struct.pack("<6f", left+width*u, top+height*v, u, v, 0, 0)
                          for u, v in ((1, 1), (0, 1), (0, 0))))
    ints(0x23000, 0, 0, 0, 0x7e092)
    ints(0x23040, 0x00780000, 0x04202100, 0xb)
    ints(0x23060, 0x005d0268, 0x0084051a)
    state = [
        0x61010011,1,0,0,0x20001,0,0x23001,0,1,0,0x21001,0,1,1,1,1,0,0,0,
        0x79190002,0x24808,0,0x1000,0x78080003,0x64018,0x22000,0,72,
        0x78090005,0x02000000,0x22220000,0x02850000,0x11230000,0x02000008,0x11110000,
        0x78100007,0,0,0,0,0,0x800,0,0x10000,0x7820000a,0,0,0x04000000,0,0,0x1f800007,0x40b06,0,0,0,0,
        0x782f0000,0,0x78240000,0x41,0x780f0000,0x60,0x78500003,0x00210000,0,0,0x7f7fffff,
        0x784e0002,0,0,0,
        0x78470002,0xffff0003,0x100001,0x300002,0x79000002,0,0x3fff3fff,0,0x784b0000,15,
        0x7b000005,0,3,0,1,0,0]
    def read_atlas():
        return b"".join(q(f"read {0x30000+i:#x} 4096").to_bytes(4096, "big")
                        for i in range(0, len(expected), 4096))

    clipped = state.copy()
    clipped[clipped.index(0x78500003)+1] |= 2
    head = submit(clipped, desc=0x1019)
    if head[1] != 0x20008 or read_atlas() != b"\xa5" * len(expected):
        raise RuntimeError("Scissored upload touched the atlas or consumed the draw")
    print("Scissored R8 copy left pending, all bytes preserved")
    ints(0x20080 + 7*4, 0x49770000)
    if submit(state, desc=0x1019)[1] != 0x20008 or read_atlas() != b"\xa5" * len(expected):
        raise RuntimeError("Unsupported memory compression consumed the draw")
    ints(0x20080 + 7*4, 0x09770000)
    print("Compressed R8 copy left pending, all bytes preserved")
    head = submit(state, desc=0x1019)
    actual = read_atlas()
    errors = sum(a != b for a,b in zip(actual, expected, strict=True))
    print(f"RECTLIST R8 Y0 subregion ring={head} bad bytes={errors}/{len(expected)}")
    if head != (4*((len(state)+1)&~1), 0) or errors:
        raise RuntimeError("Incorrect single-channel rectangle upload")

    # P99 used a linear four-channel upload for the complete 722-line signal.
    # Map two independent 6 MiB regions, including the last partial tile row.
    src_base, dst_base, pitch, height = 0x400000, 0xa00000, 7680, 722
    for i in range(6):
        table = 0x14000 + i * 4096
        q(f"writeq {0x12000+(2+i)*8:#x} {table+3:#x}")
        put(table, struct.pack("<512Q", *(src_base + (i*512+j)*4096 + 3 for j in range(512))))
    ints(0x20040,0x231dc000,0x08000000,0x02d1077f,pitch-1,0,0,0,0x09770000,src_base,*([0]*7))
    ints(0x20080,0x231df000,0x06000000,0x02d1077f,pitch-1,0,0,0,0x09770000,dst_base,*([0]*7))
    put(0x22000, b"".join(struct.pack("<6f", 1920*u, height*v, u, v, 0, 0)
                          for u, v in ((1, 1), (0, 1), (0, 0))))
    rows = []
    for y in range(height):
        row = struct.pack("<1920I", *((0x1030507 * x + 0x90b0d0f * y) & 0xffffffff for x in range(1920)))
        put(src_base + y*pitch, row)
        rows.append(row)
    rows.extend([b"\xa5" * pitch] * (-height % 32))
    size = pitch * len(rows)
    q(f"memset {dst_base:#x} {size} 0xa5")
    # Reject an unwritable final page before modifying any earlier tile.
    last = dst_base + size - 4096
    pte = 0x14000 + ((last - src_base) >> 12)*8
    q(f"writeq {pte:#x} {last+1:#x}")
    if submit(state, desc=0x1019)[1] != 0x20008 or q(f"readl {dst_base:#x}") != 0xa5a5a5a5:
        raise RuntimeError("Read-only page accepted or partially committed by RGBA8 copy")
    q(f"writeq {pte:#x} {last+3:#x}")
    head = submit(state, desc=0x1019)
    errors = 0
    for i in range(0, size, 4096):
        ty, tx = divmod(i//4096, pitch//128)
        # Build columns independently from the emulator's pixel addressing.
        want = b"".join(row[col:col+16] for col in range(tx*128, (tx+1)*128, 16)
                        for row in rows[ty*32:(ty+1)*32])
        got = q(f"read {dst_base+i:#x} 4096").to_bytes(4096, "big")
        if got != want:
            errors += sum(a != b for a,b in zip(got, want, strict=True))
    print(f"RECTLIST RGBA8 Y0 1920x722 ring={head} bad bytes={errors}/{size}")
    if head != (4*((len(state)+1)&~1), 0) or errors:
        raise RuntimeError("Incorrect RGBA8 upload or modified padding")


def clip_fixture(q, submit, staged=False):
    """Synthetic strip and matrices, using the exact private CommonShaders 20 pair."""
    from mmi_j285_eu import kernels, sources

    def put(addr, block):
        q(f"write {addr:#x} {len(block)} 0x{block.hex()}")

    # Reuse the identity PPGTT and X-tiled destination of the rectangle test.
    program = next(code for group, n, _, _, code in sources() if (group, n) == ("CommonShaders", 20))
    vs, ps = dict(kernels(program)).values()
    if (zlib.crc32(vs), zlib.crc32(ps)) != (0x16a9dc14, 0x9910eaa6):
        raise ValueError("Unexpected Gen9 kernel pair")
    put(0x21000, vs)
    put(0x21400, ps)
    put(0x23000, struct.pack("<6f", 4, -4, 0.5, 4, 4, 0.5))
    put(0x23040, bytes(12))
    identity = [float(i % 5 == 0) for i in range(16)]
    colors = [0.0]*20 + [1.0]*36
    colors[4] = colors[12] = 0.75
    colors[8] = colors[16] = 0.25
    put(0x23100, struct.pack("<56f", *colors))
    put(0x22100, bytes([0, 1, 2, 3]))
    state = [
        0x61010011,1,0,0,0x20001,0,0x23001,0,1,0,0x21001,0,1,1,1,1,0,0,0,
        0x79190002,0x24808,0,0x1000, 0x78470001,0xffff0003,0x300001,
        0x78080003,0x64014,0x22000,0,80, 0x78090003,0x285000c,0x11230000,0x2400000,0x11130000,
        0x780a0003,8,0x22100,0,4, 0x780c0300,255, 0x78550003,0x73,0,0,0,
        0x78100007,0,0,0,0,0,0x200800,0x37000405,0x210000,
        0x7820000a,0x400,0,0x04000000,0,0,0x1f000803,0x40006,0,0,0,0,
        0x78120002,0x40400,0x94000026,0x11fe20, 0x781f0004,0x600820,0,0,1,0,
        0x78510009,0x10000,0x30002,*([0]*8), 0x78150809,2,0,0x80,*([0]*7),
        0x78170809,7,0,0x100,*([0]*7), 0x78210000,0, 0x78240000,0x41,
        0x78500003,0x10000,0,0,0, 0x784e0002,0,0,0, 0x79000002,0,0x3fff3fff,0,
        0x784b0000,5, 0x7b000005,256,4,0,1,0,0]
    for mode in ("finite", "all-bad", "mixed"):
        first = float("nan") if mode == "mixed" else -1
        vertices = [(first, 1), (-1, -1), (1, 1), (1, -1)]
        put(0x22000, b"".join(struct.pack("<5f", x, y, 0, 0, 0) for x, y in vertices))
        matrix = identity if mode != "all-bad" else identity[:12] + [float("nan")]*4
        put(0x23080, struct.pack("<16f", *matrix))
        for y in range(8):
            put(0x30000 + 512*y, bytes(32))
        head = submit(state, desc=0x1019)
        errors = sum((q(f"readl {0x30000+512*y+4*x:#x}") & 0xffffff) !=
                     (0xffffff if mode == "finite" or (mode == "mixed" and x+y >= 7) else 0)
                     for y in range(8) for x in range(8))
        print(f"Gen9 CLIP {mode} ring={head} bad pixels={errors}/64")
        if errors or head != (4*((len(state)+1)&~1), 0):
            raise RuntimeError(f"Incorrect Gen9 clip result for {mode}")
    put(0x22100, bytes([0,1,2,99]))
    if submit(state, desc=0x1019)[1] != 0x20008:
        raise RuntimeError("Invalid vertex fetch retired as a clipped triangle")
    print("Out-of-range vertex left pending")
    # Odd dimensions force the staged raster to cover partial tiles and
    # unequal row counts. Check all RGB bytes, X bytes and row padding.
    width, height, pitch, base = 257, 129, 1536, 0x50000
    expected = bytearray([0xa5]) * (pitch * 136)
    for i in range(0, len(expected), 4096):
        q(f"writeq {0x13000+((base+i)>>12)*8:#x} {base+i+3:#x}")
        put(base+i, expected[i:i+4096])
    put(0x20048, struct.pack("<II", (height-1) << 16 | (width-1), pitch-1))
    put(0x20060, struct.pack("<Q", base))
    put(0x23000, struct.pack("<6f", width/2, -height/2, 0.5, width/2, height/2, 0.5))
    put(0x22100, bytes([0, 1, 2, 3]))
    put(0x22000, b"".join(struct.pack("<5f", x, y, 0, 0, 0)
                          for x, y in ((-1, 1), (-1, -1), (1, 1), (1, -1))))
    last_pte = 0x13000 + ((base+len(expected)-4096) >> 12)*8
    q(f"writeq {last_pte:#x} 0")
    if submit(state, desc=0x1019)[1] != 0x20008 or q(f"readl {base:#x}") != 0xa5a5a5a5:
        raise RuntimeError("Incomplete target map wrote a partial draw")
    if staged:
        # A covered but unchanged page must still be writable.
        last_page = base + len(expected) - 4096
        q(f"writel {last_page:#x} 0xa5ffffff")
        q(f"writeq {last_pte:#x} {last_page+1:#x}")
        if submit(state, desc=0x1019)[1] != 0x20008 or q(f"readl {base:#x}") != 0xa5a5a5a5:
            raise RuntimeError("Read-only page accepted or partially committed")
        q(f"writel {last_page:#x} 0xa5a5a5a5")
    q(f"writeq {last_pte:#x} {base+len(expected)-4096+3:#x}")
    head = submit(state, desc=0x1019)
    for y in range(height):
        for x in range(width):
            off = (y//8*3+x//128)*4096 + (y%8)*512 + (x%128)*4
            expected[off:off+3] = bytes([255])*3
    actual = b"".join(q(f"read {base+i:#x} 4096").to_bytes(4096, "big")
                      for i in range(0, len(expected), 4096))
    errors = sum(a != b for a,b in zip(actual, expected, strict=True))
    print(f"Gen9 X-tile 257x129 ring={head} bad bytes={errors}/{len(expected)}")
    if errors or head != (4*((len(state)+1)&~1), 0):
        raise RuntimeError("Incorrect X-tiled draw or modified padding")


def isys_fixture(q, ipu):
    """Actual command/response ABI, with an absent video source."""
    def store(addr, data):
        q(f"write {addr:#x} {len(data)} 0x{data.hex()}")

    def get(index):
        return q(f"readl {ipu+0x108000+index*4:#x}")

    def put(index, value):
        q(f"writel {ipu+0x108000+index*4:#x} {value:#x}")

    cfg = bytearray(268)
    struct.pack_into("<II", cfg, 28, 722, 1920)
    struct.pack_into("<III", cfg, 84, 1920, 722, 0x00180024)
    struct.pack_into("<5I", cfg, 132, 1920, 722, 7680, 0, 0x1b030001)
    cfg[256], cfg[257], cfg[262] = 1, 1, 4
    store(0x12400, struct.pack("<QII", 0, 0x80010700, 0))
    put(6, 1)
    if get(7) or get(10):
        raise RuntimeError("IPU accepted an invalid stream configuration")
    store(0x12700, cfg)
    store(0x12900, struct.pack("<QII", 0x1234, 0x1801000, 0))
    for i, (kind, ptr, handle) in enumerate(((0, 0x80010700, 0), (2, 0x80010900, 0x1234),
                                             (5, 0, 0), (6, 0, 0))):
        store(0x12400 + i * 16, struct.pack("<QII", handle, ptr, kind))
        put(6, (i + 1) % 4)
        if (get(7) != (i + 1) % 4 or get(10) != get(7) or
                q(f"readl {0x12f40+64*i+56:#x}") != kind << 8 or
                q(f"readq {0x12f40+64*i:#x}") != handle or q(f"readl {ipu+0x94:#x}")):
            raise RuntimeError(f"Bad ISYS command response for {kind}")
        put(11, get(10))
    print("ISYS rejected invalid RGB, acknowledged OPEN, START_CAPTURE, FLUSH, CLOSE and wrapped")


def csi_fixture(q, ipu, receiver, root, bgrx, video):
    """Reuse the synthetic ISYS queues and verify CSI DMA plus level/clear semantics."""
    def put(off, val):
        q(f"writel {ipu+off:#x} {val:#x}")

    def get(off):
        return q(f"readl {ipu+off:#x}")

    before_arm = mono_us() - 1
    for off, value in ((0x16c004, 4), (0x16c000, 1), (0x16c404, 0x3333), (0x16c410, 0x3333),
                       (0x17c004, 0x40001878), (0x17c010, 0x40001878), (0x108018, 2), (0x10802c, 2)):
        put(off, value)
    if get(0x10801c) != 2 or get(0x108028) != 2:
        raise RuntimeError("CSI command queue did not restart")
    pixels = b"\x7e\x5c\x3b\0" * 3839 + b"\x23\x45\x67\0"
    reference = None
    if video:
        raster = b"".join(struct.pack("<I", 0x120000+j) * 1024 for j in range(1350))
        reference = struct.pack("<II", 1, zlib.crc32(raster))
        (root / "csi-video-1.bin").write_bytes(reference + raster)
    (root / "csi.bin").write_bytes(csi_packet(1, mono_us(), pixels, reference))
    receiver(2, 0x40)
    q("clock_step 10000000")
    if get(0x94) or get(0x108028) != 2:
        raise RuntimeError("CSI capture succeeded while output was gated")
    receiver(2, 0x80)
    q("clock_step 10000000")
    if get(0x94) or get(0x108028) != 2:
        raise RuntimeError("CSI capture succeeded with an unmapped destination")
    first = 0x300000
    last = first + 722 * 7680
    q(f"writel {first:#x} 0xf0f0f0f0")
    q(f"writel {last:#x} 0x12345678")
    for i in range(2):
        q(f"writel {0x10018+4*i:#x} {0x14+i:#x}")
    table = struct.pack("<1354I", *range(first >> 12, (first >> 12)+1354))
    for j in range(0, len(table), 2048):
        chunk = table[j:j+2048]
        q(f"write {0x14004+j:#x} {len(chunk)} 0x{chunk.hex()}")
    (root / "csi.bin").write_bytes(csi_packet(1, before_arm, pixels, reference))
    q("clock_step 10000000")
    if get(0x108028) != 2 or get(0x94) or q(f"readl {first:#x}") != 0xf0f0f0f0:
        raise RuntimeError("CSI accepted a frame from before START_CAPTURE")
    if video:
        # A previous image cached for a different generation must not pass.
        bad = struct.pack("<II", 3, zlib.crc32(raster))
        (root / "csi.bin").write_bytes(csi_packet(2, mono_us(), pixels, bad))
        q("clock_step 10000000")
        if get(0x108028) != 2 or get(0x94) or q(f"readl {first:#x}") != 0xf0f0f0f0:
            raise RuntimeError("CSI accepted a mismatched raster generation")
    (root / "csi.bin").write_bytes(csi_packet(2, mono_us(), pixels, reference))
    # Straddle a page boundary. An inaccessible DONE slot must not expose
    # the preceding PIN_READY to the guest or advance the write index.
    q("writel 0x11044 0")
    q("clock_step 10000000")
    if get(0x108028) != 2 or get(0x94) or q("readl 0x12ff8") != 0x700:
        raise RuntimeError("CSI published a partial response pair")
    q("writel 0x11044 0x13")
    q("clock_step 10000000")
    expected = (0x7e5c3b, 0x234567) if bgrx else (0x3b5c7e, 0x674523)
    if ([get(i) for i in (0x94, 0x17c008, 0x16c408, 0x108028)] != [1, 0x40000800, 3, 0]
            or q(f"readl {first:#x}") != (0x120000 if video else 0)
            or q(f"readl {last-15360:#x}") != expected[0]
            or q(f"readl {last-4:#x}") != expected[1] or q(f"readl {last:#x}") != 0x12345678
            or q("readl 0x12ff8") != 0x700 or q("readl 0x13038") != 0xb00
            or q("readq 0x12fc8") != 0x1234 or q("readl 0x12fd0") != 0x1801000
            or q("readq 0x13008") or q("readl 0x13010")):
        raise RuntimeError("CSI frame, ABI or IRQ verification failed")
    if video:
        for page in range(1350):
            if q(f"readl {first+4096*page+4092:#x}") != 0x120000+page:
                raise RuntimeError(f"Incorrect BGRX raster page {page}")
        print("CSI BGRX generation mismatch rejected, 1350/1350 page markers verified")
    for off, value in ((0x9c, 1), (0x17c00c, 0x40000800), (0x16c40c, 3)):
        put(off, value)
    if any(get(i) for i in (0x94, 0x17c008, 0x16c408)):
        raise RuntimeError("CSI pending after clear")
    if video:
        # Return the same buffer for a new frame without a video layer.
        put(0x10802c, 0)
        again = struct.pack("<QII", 0x1234, 0x80010900, 3)
        q(f"write 0x12420 16 0x{again.hex()}")
        put(0x108018, 3)
        put(0x10802c, 1)
        (root / "csi.bin").write_bytes(csi_packet(3, mono_us(), pixels, bytes(8)))
        q("clock_step 10000000")
        if (get(0x108028) != 3 or get(0x94) != 1 or q("readl 0x12ff8") != 0xc00
                or q(f"readl {last-4:#x}") != expected[1] or q(f"readl {last:#x}") != 0x12345678
                or any(q(f"readl {first+4096*i+4092:#x}") for i in range(1350))):
            raise RuntimeError("Video to annotation-only transition leaked a previous image")
        for off, value in ((0x9c, 1), (0x17c00c, 0x40000800), (0x16c40c, 3)):
            put(off, value)
        print("CSI video removed, 1350 pages black with fresh bands in the same buffer")
    print("CSI output gated, unmapped and stale rejected, 1920x722 DMA bounded, atomic PIN_READY and DONE, IRQ cleared")


def analog_fixture(q):
    """The missing analog camera must report a NACK, never a successful write."""
    base = 0xb9000000
    for off, value in ((0x10, base), (0x14, 0), (4, 6), (0x3c, 11)):
        q(f"outl 0xcf8 {0x8000b000 + off:#x}")
        q(f"outl 0xcfc {value:#x}")
    if q("inl 0xcfc") & 0xffff != 0x116:
        raise RuntimeError("Missing I2C0 INTA on GSI 22")
    for off, value in ((0x6c, 0), (0, 0x65), (4, 0x21), (0x30, 0x40), (0x6c, 1),
                       (0x10, 0x0f), (0x10, 0x280)):
        q(f"writel {base+off:#x} {value:#x}")
    if q(f"readl {base+0x2c:#x}") != 0x40 or q(f"readl {base+0x80:#x}") != 1:
        raise RuntimeError("Missing 7-bit address NACK on I2C0")
    q(f"readl {base+0x54:#x}")
    if q(f"readl {base+0x2c:#x}"):
        raise RuntimeError("Uncleared I2C0 transmit abort")
    print("I2C0 INTA GSI 22, no camera, NACK at 0x21 and TX_ABRT cleared")


def receiver_fixture(q):
    """Run transactions through the DesignWare controller, including repeated START."""
    base = 0xbb000000
    for off, value in ((0x10, base), (0x14, 0), (4, 6)):
        q(f"outl 0xcf8 {0x8000b100 + off:#x}")
        q(f"outl 0xcfc {value:#x}")
    for off, value in ((0x6c, 0), (0, 0x65), (4, 0x34), (0x30, 0), (0x6c, 1)):
        q(f"writel {base+off:#x} {value:#x}")

    def reg(index, value=None):
        q(f"writel {base+0x10:#x} {index:#x}")
        q(f"writel {base+0x10:#x} {0x700 if value is None else 0x200 | value:#x}")
        flags = q(f"readl {base+0x34:#x}")
        if flags & 0x40 or not flags & 0x200:
            raise RuntimeError(f"Bad I2C1 transaction at {index:#x}: {flags:#x}")
        q(f"readl {base+0x60:#x}")
        if value is None:
            return q(f"readl {base+0x10:#x}") & 255

    ident = bytes(reg(i) for i in range(0xf0, 0xf6))
    reg(0x6c, 0xff)
    reg(1, 6)
    if ident != b"_UB940" or reg(1) != 4 or reg(0x6c) != 0:
        raise RuntimeError(f"Receiver identity or reset failed: {ident!r}")
    for bank, value in ((1, 2), (2, 5)):
        reg(0x34, bank)
        reg(0x1d, value)
    reg(0x34, 1)
    if reg(0x1d) != 2:
        raise RuntimeError("UB940 GPIO bank leakage")
    reg(0x6c, 0x16)
    if reg(0x6d) != 2 or reg(0x1c) & 1:
        raise RuntimeError("Unexpected video carrier before lock")
    return reg


def audio_node_fixture(q, catalog):
    """Drive the SPI1 FIFO over QTest without a guest or physical bus."""
    for off, value in ((0x10, 0xb8000000), (0x14, 0), (4, 6)):
        q(f"outl 0xcf8 {0x8000c900 + off:#x}")
        q(f"outl 0xcfc {value:#x}")
    q("writel 0xb8000000 0x87")
    sequence = 0

    def exchange(record=b"", ack=0xd0):
        nonlocal sequence
        tx = struct.pack(">HB", len(record), sequence) + record
        sequence += 1
        tx = tx.ljust(124, b"\xff")
        tx += struct.pack(">IB", zlib.crc32(tx), ack)
        q("set_irq_in /machine/peripheral/spi1 request 0 1")
        rx = bytearray()
        for start in range(0, len(tx), 32):
            chunk = tx[start:start+32]
            q("clock_step 256000")
            for byte in chunk:
                q(f"writeb 0xb8000010 {byte:#x}")
            rx.extend(q("readb 0xb8000010") for _ in chunk)
        q("set_irq_in /machine/peripheral/spi1 request 0 0")
        if rx[-1] != 0xd0 or rx[124:128] != struct.pack(">I", zlib.crc32(rx[:124])):
            raise RuntimeError("Invalid SPI acknowledgement or frame checksum")
        length = int.from_bytes(rx[:2], "big")
        return bytes(rx[2:3+length])

    exchange(bytes.fromhex("000207810100"))
    if exchange()[1:] != bytes.fromhex("0001078802"):
        raise RuntimeError("Missing GSS ready response")
    for mode in range(3):
        if mode == 1 and exchange()[1:] != bytes.fromhex("000a1480babe000803802e3e0100"):
            raise RuntimeError("Missing ignition input")
        if exchange()[1:] != bytes.fromhex("0013078301") + bytes([mode]) + bytes(17):
            raise RuntimeError(f"Incorrect startup step {mode}")
        exchange(bytes.fromhex("0012078401") + bytes([mode]) + bytes(16))
    instruments = exchange()[1:]
    if not instruments or instruments.endswith(bytes.fromhex("000406834c4f0000")) == catalog:
        raise RuntimeError("Unexpected initial operating-state input")
    q("clock_step 260000000")
    unconfirmed = exchange(ack=0xe1)
    if (unconfirmed[1:] != bytes.fromhex("00481480babe006003e0ef8a") + bytes(24)
            + bytes.fromhex("babe00800410f14c") + bytes(32) or exchange() != unconfirmed):
        raise RuntimeError("Installation records or retry changed")
    q("clock_step 510000000")
    if exchange()[1:] != bytes.fromhex("0004069102000000"):
        raise RuntimeError("Incorrect AudioSD availability vector")
    print("SPI1 startup, KL15, AudioSD, installation retry and presence vector verified")
    exchange(bytes.fromhex("000206831c45" if catalog else "000206831c43"))
    if exchange(bytes.fromhex("000206831c42"))[1:]:
        raise RuntimeError("Unsolicited AudioSD version response")
    answer = exchange(ack=0xe1)
    if answer[1:] != bytes.fromhex("000806834c42030031000409") or exchange() != answer or exchange()[1:]:
        raise RuntimeError("AudioSD version response or retry mismatch")
    print("AudioSD version returned on matching Get only, retry identical")
    if catalog:
        requests = {
            "1c41": ("0008068480114c4103003100", "00080684c004093801000000", "00070684c10000000a0000"),
            "1c43": ("0008068380084c4338010000", "00050683c000000000"),
            "1c44": ("000306834c440a",),
            "1c4f": ("000406834c4f0000",),
        }
        for header, packets in requests.items():
            if exchange(bytes.fromhex("00020683"+header))[1:]:
                raise RuntimeError("Unsolicited AudioSD data")
            for packet in packets:
                first = exchange(ack=0xe1)
                if first[1:] != bytes.fromhex(packet) or exchange() != first:
                    raise RuntimeError(f"Incorrect AudioSD segment or retry for {header}: {first.hex()}")
        q("clock_step 940000000")
        for _ in range(3):
            if exchange()[1:].startswith(bytes.fromhex("000306834c44")):
                raise RuntimeError("Early AudioSD heartbeat")
        q("clock_step 70000000")
        if exchange()[1:] != bytes.fromhex("000306834c440a"):
            raise RuntimeError("Missing AudioSD heartbeat")
        print("AudioSD StatusAll, FunctionList, Heartbeat and FSG reassembled, retries identical")


def gpu_fixture(args, output, root):
    """Exercise the graphics BAR with qtest, without a guest or vehicle data."""
    command = [args.qemu, "-L", board.EMU, "-no-user-config", "-nodefaults",
               "-machine", "q35,accel=qtest", "-display", "none", "-nic", "none", "-m", "96M",
               "-device", "apollo-500,addr=02.0,x-scan-each=on", "-qtest", "stdio",
               "-qtest-log", "/dev/null"]
    if args.lvds_lock_ms:
        command.extend(["-device", f"apollo-host,addr=01.0,x-lvds-lock-ms={args.lvds_lock_ms}"])
    if args.spi_test:
        command.extend(["-device", "apollo-spi0,addr=19.0,multifunction=on",
                        "-device", "apollo-spi1,id=spi1,addr=19.1,multifunction=on,"
                        "x-kss-bench=run,x-kl15=1,x-mmi-equipment=1,x-bap-audio=on,"
                        f"x-audio-node={AUDIOSD_NODE[args.audio_node or 'configured']}"])
    gpu_options(command, args)
    save(output/"run.json", dict(utc=datetime.now(timezone.utc).isoformat(),
         category="SYNTHETIC", command=list(map(str, command)), sha256=digest(args.qemu)))
    bar = 0xc0000000
    with (output/"qemu.log").open("xb") as log, subprocess.Popen(
            command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=log, text=True) as proc:
        def q(cmd):
            print(cmd, file=proc.stdin, flush=True)
            if not select.select([proc.stdout], [], [], 4)[0]:
                raise TimeoutError(cmd)
            response = proc.stdout.readline().strip().split()
            if not response or response[0] != "OK":
                raise RuntimeError(f"qtest failed on {cmd}: {response}")
            return int(response[1], 0) if len(response) > 1 else None

        def write(off, value):
            q(f"writel {bar+off:#x} {value:#x}")

        def read(off):
            return q(f"readl {bar+off:#x}")

        try:
            if args.ipu:
                ipu = 0xba000000
                q("outl 0xcf8 0x80001800")
                if q("inl 0xcfc") != 0x5a888086:
                    raise RuntimeError("IPU PCI identity mismatch")
                for off, value in ((0x10, ipu), (0x14, 0), (4, 6)):
                    q(f"outl 0xcf8 {0x80001800+off:#x}")
                    q(f"outl 0xcfc {value:#x}")
                states = [q(f"readl {ipu+0x5c:#x}")]
                for off, value in ((0x34, 0x80000004), (0x38, 0x80001212), (0x34, 0), (0x88, 1)):
                    q(f"writel {ipu+off:#x} {value:#x}")
                    states.append(q(f"readl {ipu+0x5c:#x}"))
                q(f"writel {ipu+0x98:#x} 0xffffffff")
                q(f"writel {ipu+0x10000:#x} 0xdeadbeef")
                if states != [3, 0xa00003, 0xfa00003, 0xf000003, 0xf002003] or any(
                        q(f"readl {ipu+off:#x}") for off in (0x90, 0x94, 0x10000)):
                    raise RuntimeError("IPU power domain or interrupt test failed")
                print("IPU 8086:5a88 power", *map(hex, states), "IRQ idle")
                if q(f"readl {ipu+0x1e043c:#x}"):
                    raise RuntimeError("IPU ISYS FIFO available while powered off")
                q("writel 0x10800 0x11")
                q("writel 0x11040 0x12")
                q("writel 0x11044 0x13")
                q("writel 0x12000 0x1234abcd")
                for off, value in ((0x34, 0x80000004), (0x1e0104, 0x10), (0x1e0200, 1),
                                   (0x1e0000, 1), (0x1e020c, 0x80010000), (0x1e020c, 0x80020000)):
                    q(f"writel {ipu+off:#x} {value:#x}")
                if (q(f"readl {ipu+0x1e043c:#x}") != 2 or q("readl 0x12000") != 0x1234abcd
                        or q(f"readl {ipu+0x1e0104:#x}") != 0x10):
                    raise RuntimeError("IPU MMU invalidation failed")
                trace = (output / "qemu.log").read_bytes()
                if (b"iova=80010000 pa=12000 walks=1 faults=0" not in trace or
                        b"iova=80020000 pa=0 walks=2 faults=1" not in trace):
                    raise RuntimeError("IPU ZLW page walk failed")
                print("IPU ZLW translated, unmapped, payload unmodified, FIFO empty")
                for off, value in ((0x1e0004, 0x10), (0x100010, 0x6000), (0x100004, 0x40),
                                   (0x108008, 0x57a7e000), (0x10800c, 0x57a7f000),
                                   (0x108004, 0x80010100), (0x100000, 0x100a)):
                    q(f"writel {ipu+off:#x} {value:#x}")
                if (q(f"readl {ipu+0x108008:#x}") != 0x57a7e000 or
                        q(f"readl {ipu+0x100000:#x}") != 0x20):
                    raise RuntimeError("IPU accepted missing queues")
                for addr, data in (
                        (0x12100, struct.pack("<7I", 0, 2, 2, 0x80010200, 0x80010240, 0, 0)),
                        (0x12200, struct.pack("<Q6I", 0, 0x80010300, 2, 16, 4, 5, 0)),
                        (0x12220, struct.pack("<Q6I", 0, 0x80010400, 4, 16, 6, 7, 0)),
                        (0x12240, struct.pack("<Q6I", 0, 0x80010340, 2, 12, 8, 9, 0)),
                        (0x12260, struct.pack("<Q6I", 0, 0x80010f40, 4, 64, 10, 11, 0))):
                    q(f"write {addr:#x} {len(data)} 0x{data.hex()}")
                q(f"writel {ipu+0x100000:#x} 0x100a")
                if (q(f"readl {ipu+0x108008:#x}") != 0x57a7e001 or
                        q(f"readl {ipu+0x100000:#x}") != 8 or q(f"readl {ipu+0x94:#x}")):
                    raise RuntimeError("IPU queue configuration failed")
                isys_fixture(q, ipu)
            if args.analog_irq_us:
                analog_fixture(q)
            receiver = receiver_fixture(q) if args.ub940 else None
            if args.lvds_lock_ms:
                pad = 0xd0c50550
                before = q(f"readl {pad:#x}")
                q(f"clock_step {args.lvds_lock_ms * 1000000}")
                after = q(f"readl {pad:#x}")
                q(f"writel {pad:#x} 0x300")
                disabled = q(f"readl {pad:#x}")
                print(f"North10 carrier {before:#x} -> {after:#x}, RX disabled {disabled:#x}")
                if (before, after, disabled) != (0x100, 0x102, 0x300):
                    raise RuntimeError("North10 input qualification failed")
            if receiver:
                status = receiver(0x6d)
                receiver(2, 0x40)
                if (status != 2 + bool(args.lvds_lock_ms) or receiver(0x6d) != 2 or
                        receiver(0x1c) & 1 != bool(args.lvds_lock_ms)):
                    raise RuntimeError("UB940 carrier and CSI output were not independent")
                receiver(2, 0x80)
                if receiver(0x6d) != status:
                    raise RuntimeError("UB940 CSI output did not resume")
                print("UB940 I2C1 identity, reset, GPIO banks, CSI_PASS", status & 1, "output gated")
            if args.csi_input:
                csi_fixture(q, ipu, receiver, root, args.csi_bgrx, args.csi_video)
            if args.ipu:
                q(f"writel {ipu+0x10800c:#x} 0x57a7f001")
                if q(f"readl {ipu+0x108008:#x}") != 0x57a7e002:
                    raise RuntimeError("IPU shutdown failed")
                print("IPU syscom missing descriptors rejected, valid queues opened and closed")
            for offset, value in [(0x10, bar), (0x14, 0), (0x18, 0xd0000000), (0x1c, 0), (4, 6)]:
                q(f"outl 0xcf8 {0x80001000+offset:#x}")
                q(f"outl 0xcfc {value:#x}")
            print("SYNTHETIC qtest, no guest")
            write(0xa090, 0x80040000)
            write(0xf44, 0x0100a090)
            write(0xf44, 0x8100a090)
            busy, value = read(0xf44), read(0xf40)
            print(f"RC6 read command={busy:#010x} data={value:#010x}")
            expected = (0x0100a090, 0x80040000) if args.gt_port else (0x8100a090, 0)
            if (busy, value) != expected:
                raise RuntimeError("Unexpected indirect read")
            write(0xf40, 0x18000000)
            write(0xf44, 0xa090)
            write(0xf44, 0x8000a090)
            result = read(0xa090)
            print(f"RC6 direct read after indirect write={result:#010x}")
            if result != (0x18000000 if args.gt_port else 0x80040000):
                raise RuntimeError("Inconsistent indirect write")
            for invalid in (0x9100a090, 0x8200a090, 0x8100a091, 0x80000f44):
                write(0xf44, invalid)
                if read(0xf44) != invalid or read(0xa090) != result:
                    raise RuntimeError("Unsupported command acknowledged")
            print("4 unsupported commands pending, target unchanged")
            for target, domain in [(0x9400, 3), (0x2360, 1)]:
                write(target, 0x12233445)
                op = (domain << 28) | target
                write(0xf44, 0x81000000 | op)
                if args.gt_port and (read(0xf44) != 0x1000000 | op or read(0xf40) != 0x12233445):
                    raise RuntimeError("Counter domain read failed")
                write(0xf40, 0x12345678)
                write(0xf44, 0x80000000 | op)
                if read(target) != (0x12345678 if args.gt_port else 0x12233445):
                    raise RuntimeError("Counter domain write failed")
                print(f"GT selector {domain} target={target:#x} direct readback={read(target):#x}")
            # Independent ring in guest RAM, with identity GGTT mapping.
            for page in range(1, 7):
                q(f"writeq {bar+0x800000+8*page:#x} {page*4096+1:#x}")

            def submit(words, base=0x2000, desc=0x1001, *, cancel=False):
                write(0x941c, 1)
                padded = words + [0] * (len(words) % 2)
                for off, value in [(0x10, base+0x34), (0x14, 0), (0x1c, 4*len(padded)), (0x24, 0x3000)]:
                    q(f"writel {0x2000+off:#x} {value:#x}")
                block = struct.pack(f"<{len(padded)}I", *padded)
                q(f"write 0x3000 {len(block)} 0x{block.hex()}")
                for value in (0, 0, 1, desc):
                    write(base+0x230, value)
                if args.rcs_slice_us and base == 0x2000:
                    if read(base+0x234) != 0x20008 or q("readl 0x2014") != 0:
                        raise RuntimeError("Render ring advanced before its first timer")
                    if cancel:
                        write(0x941c, 1)
                    q("clock_step 1")
                return read(base+0x34), read(base+0x234)

            checks = [
                ("immediate", [0x7a000004, 0x01104000, 0x4000, 0, 0xaa, 0xbb], 0x2000, (24,0)),
                ("clock gate", [0x11000001,0x2360,0x1,0,0x11000001,0x2b04,0x00600060,0], 0x2000, (32,0)),
                ("single word", [0x680b0001,0x7b000005,4,3,0,1,0,0], 0x2000, (4,0x20008)),
                ("flush", [0x13000083,0,0,0,0,0], 0x12000, (24,0)),
                ("truncated", [0x7b000005,4,3,0], 0x2000, (0,0x20008)),
            ]
            errors = []
            if args.rcs_slice_us:
                submit(checks[0][1], cancel=True)
                q("clock_step 1000000")
                if read(0x2234) or q("readq 0x4000") or q("readl 0x2014"):
                    raise RuntimeError("Reset failed to cancel deferred render work")
                print("Deferred RCS reset kept head and post-sync unchanged")
            for name, words, base, expected in checks:
                got = submit(words, base)
                print(f"{name} head={got[0]} state={got[1]:#x} expected={expected}")
                if got != expected:
                    errors.append(name)
            if q("readq 0x4000") != 0xbb000000aa:
                errors.append("post-sync payload")
            write(0x2b00, 0x15)
            write(0x91b8, 0x89abcdef)
            before = read(0x2358)
            q("clock_step 1000000")
            report = [0x12400002,0x91b8,0x4100,0, 0x14000002,0x4201,0,0x2244]
            head = submit(report)
            actual = [q(f"readl {off:#x}") for off in (0x4100,0x4200,0x4204,0x4208)]
            print(f"OA snapshot {actual} ring={head}")
            if head != (32,0) or actual != [0x89abcdef,0x2244,(before+12500)&0xffffffff,1]:
                errors.append("OA snapshot")
            if errors:
                raise RuntimeError(f"GPU fixture failed: {errors}")
            rectangle_fixture(q, submit, args.rect)
            if args.clip_test:
                clip_fixture(q, submit, bool(args.raster_workers))
            if args.rect:
                atlas_fixture(q, submit)
            # SPI advances the shared clock beyond the receiver lock timer.
            if args.spi_test:
                audio_node_fixture(q, args.audio_node == "catalog")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def experiment(args, output, root):
    command = board.board(root, args.paired, hmi_test=not args.light)
    board.wire_companion(root, command, graphics=True, audio=not args.no_hda, live=args.live,
                         spi_test=args.spi != "off", video_test=True)
    entries = build_probe(root, args.capture, args.app_trace, args.display_trace)
    save(output / "sites.json", entries)
    command[0] = args.qemu
    plugin = "./lifecycle.so"
    if args.flow:
        site, = (s for s in entries if s["label"] == args.flow and s["regs"] != ["mem"])
        plugin += f",flow={site['pa']:x}"
    command += ["-plugin", plugin]
    if args.capture:
        command += ["-plugin", f"./gles.so,frames={args.capture}"]
    if args.spi not in ("off","high"):
        device_options(command, "apollo-spi1", f"x-kss-bench={args.spi}")
    if args.ignition is not None:
        device_options(command, "apollo-spi1", f"x-kl15={args.ignition}")
    if args.vehicle_input:
        device_options(command, "apollo-spi1", "x-vehicle-input=on")
    if args.mmi_equipment is not None:
        device_options(command, "apollo-spi1", f"x-mmi-equipment={MMI_EQUIPMENT[args.mmi_equipment]}")
    if args.audio_node:
        device_options(command, "apollo-spi1", f"x-audio-node={AUDIOSD_NODE[args.audio_node]}")
    for flag in ("clock_rome", "italian", "classic", "base_coding", "bap_audio", "mfl"):
        if getattr(args, flag):
            device_options(command, "apollo-spi1", f"x-{flag.replace('_', '-')}=on")
    if args.mfl_key:
        device_options(command, "apollo-spi1", f"x-mfl-key={MFL_KEYS[args.mfl_key]}")
        if args.speed_kmh is None and args.tach_rpm is None:
            device_options(command, "apollo-spi1", f"x-step-ms={args.step_ms}")
    if args.lvds_lock_ms:
        device_options(command, "apollo-host", f"x-lvds-lock-ms={args.lvds_lock_ms}")
    if args.speed_kmh is not None or args.tach_rpm is not None:
        steps = [f"x-step-ms={args.step_ms}", f"x-hold-ms={args.hold_ms}"]
        if args.speed_kmh is not None:
            steps.append(f"x-speed-kmh={args.speed_kmh}")
        if args.tach_rpm is not None:
            steps.append(f"x-tach-rpm={args.tach_rpm}")
        device_options(command, "apollo-spi1", ",".join(steps))
    if args.dac:
        device_options(command, "apollo-i2c2", "x-audio-addr=0x18,x-audio-gsi20=on")
    if args.dac_sample_us:
        device_options(command, "apollo-i2c2", f"x-audio-irq-us={args.dac_sample_us}")
    if args.irq_trace:
        with (root/"events").open("a") as out:
            out.write("ioapic_mem_write\npci_cfg_write\nx86_gsi_interrupt\n")
    if args.eoi_trace:
        with (root/"events").open("a") as out:
            out.write("ioapic_set_irq\nioapic_set_remote_irr\nioapic_clear_remote_irr\n"
                      "ioapic_eoi_delayed_reassert\n")
    gpu_options(command, args)
    if args.timing == "window":
        command += ["-qmp", "unix:tcg.sock,server=on,wait=off"]
    elif args.timing == "nochain":
        command += ["-d", "nochain"]
    paths = [args.qemu, board.EMU/"qemu-system-arm", root/"stage.initrd", root/"stage.elf",
             root/"exec.so", root/"lifecycle.so", root/"lifecycle.sites", Path(__file__),
             Path(board.__file__), Path(__file__).with_name("mmi_j285_lifecycle.c")]
    if args.capture:
        paths.extend([root/"gles.so", root/"gles.sites", Path(__file__).with_name("mmi_j285_capture.c")])
    save(output/"run.json", dict(utc=datetime.now(timezone.utc).isoformat(),
         load=os.getloadavg(), free=shutil.disk_usage(output).free, command=list(map(str, command)),
         sha256={p.name:digest(p) for p in paths}, options={k:str(v) for k,v in vars(args).items()}))
    viewer = ROOT / "live" if args.live else None
    peer = board.partner(root, live=args.live, viewer=viewer, media=args.media) if args.paired else nullcontext()
    link = board.Link(root, trace=True) if args.paired else None
    scan = board.Scanout(hmi_test=True)
    marks, frames = [], []
    def mark(name):
        marks.append((mono_us(), name))
    markers = {b"dint_init successful":"display.ok", b"Esel version:":"esel.banner",
               b"Download File: /bin/logtransfer.out":"logtransfer.load",
               b"'hmi' failed to start-up":"timeout.hmi.log", b"'audio_player' failed to start-up":"timeout.audio.log",
               b"TM_6_DEV_ADDR_CONFIG_COMPLETE":"ethernet.configured",
               b"'HMI' timeout":"timeout.runtime.log", b"Task 'gtf2.":"gtf2.exception.log",
               b"Requesting reset: ComponentId 4":"reset.hmi.log"}
    live = LivePlane(viewer, output, args.record_changes, args.require_cycles) if viewer else None
    vehicle = VehicleInput(viewer, output, root, args.mfl) if args.vehicle_input else None
    cluster = (ClusterInput(viewer, output, root, args.csi_input, args.csi_band, args.csi_video)
               if args.csi_input else None)
    try:
        with peer as sender:
            mark("qemu.launch")
            with board.running(command, root, root/"qemu.log", capture_stderr=True) as proc:
                if not board.load_stage(root, proc):
                    raise RuntimeError("STAGE2 failed")
                mark("stage2.observed")
                if args.timing == "window":
                    board.set_chaining(root, False)
                    mark("qmp.nochain")
                with board.ethernet_guest(root, proc) as sam:
                    mark("sam.launch")
                    if not board.display_starting(root, proc):
                        raise RuntimeError("Early graphics failure")
                    if args.timing == "window":
                        board.set_chaining(root, True)
                        mark("qmp.none")
                    if cluster:
                        cluster.start()
                    deadline = time.monotonic() + args.duration
                    while True:
                        if any(p and p.poll() is not None for p in (proc,sam,sender)):
                            raise RuntimeError("Guest stopped early")
                        console = (root/"console").read_bytes()
                        for token in list(markers):
                            if token in console:
                                mark(markers.pop(token))
                        if link:
                            link.sample()
                        if vehicle:
                            vehicle.sample()
                        if cluster:
                            cluster.tick()
                        state = scan.sample(root, console)
                        if state and (not frames or state["frame"] != frames[-1][1]["frame"]):
                            frames.append((mono_us(), state))
                        if live and scan.fresh():
                            live.sample(root, state)
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        time.sleep(min(left, 0.05))
                    mark("observation.end")
                    fresh = scan.fresh()
        if link:
            marks.extend((t*1000, name) for t,name in link.timeline)
    finally:
        if cluster:
            cluster.close()
        if vehicle:
            vehicle.close()
        if live:
            live.close()
        save(output/"host.json", sorted(marks))
        save(output/"planes.json", frames)
        for sample in sorted(root.glob("scan-*.bgrx")):
            if sample.is_file() and sample.stat().st_size == 1920*720*4:
                shutil.copyfile(sample, output/sample.name)
        for name in ("console","qemu.log","sam.log","mmi.log","matches","lifecycle.trace",
                     "scan.state","trace","from-j285","from-ivi","primary.bgrx","flow.trace","gles.trace"):
            if (root/name).is_file():
                shutil.copyfile(root/name, output/name)
        if (output/"console").exists():
            log = (output/"console").read_text(errors="replace")
            failures = re.findall(r"Task '[^']+' failed with exception[^\n]*", log)
            for name in re.findall(r"Task ([a-zA-Z0-9._-]+) encountered an exception", log):
                if not any(f"'{name}'" in failure for failure in failures):
                    failures.append(f"Task '{name}' encountered an exception")
            save(output/"exceptions.json", failures)
            print("Task exceptions", failures)
        if (output/"lifecycle.trace").is_file():
            guest_failed = sys.exc_info()[0] is not None
            try:
                summarize(output, args.require_render)
            except (ValueError, RuntimeError) as error:
                if not guest_failed:
                    raise
                print("Incomplete observations", error)
    if cluster and cluster.error is not None:
        raise RuntimeError("CSI transport failed") from cluster.error
    if not (output/"totals.json").is_file():
        raise RuntimeError("No complete lifecycle summary")
    if not fresh:
        raise RuntimeError("Primary plane did not advance")
    if args.require_render:
        metrics = json.loads((output / "rendering.json").read_text())
        if not metrics["passed"]:
            raise RuntimeError("Rendering verification failed: " + ", ".join(metrics["failures"]))
    if args.require_capture:
        capture = json.loads((output / "capture.json").read_text())
        if not capture["passed"]:
            raise RuntimeError("CSI verification failed: " + ", ".join(capture["failures"]))
    if args.require_composite:
        composite = json.loads((output / "composite.json").read_text())
        if not composite["passed"]:
            raise RuntimeError("Audio composition failed: " + ", ".join(composite["failures"]))
    board.report(root, link, graphics=True, spi_test=args.spi != "off", video_test=True,
                 hmi_test=not args.light, timeout_seen=scan.timeout_seen)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("name", type=str)
    parser.add_argument("--duration", type=int, default=38)
    parser.add_argument("--require-render", type=int, default=0, metavar="SECONDS",
                        help="Require continuous successful render, EGL, ESEL and visible A1")
    parser.add_argument("--require-capture", action="store_true", help="Also enforce CSI evidence for the requested interval")
    parser.add_argument("--require-composite", action="store_true",
                        help="Require visible live P3853 pixels on A1 after every Audio request")
    parser.add_argument("--require-cycles", type=int, default=0,
                        help="Require exactly N Audio/cluster menu cycles with identical A1 on return")
    parser.add_argument("--timing", choices=("window","default","nochain"), default="window")
    parser.add_argument("--spi", choices=("off","high","idle","ready","restore","comm","run"), default="off")
    parser.add_argument("--no-hda", action="store_true")
    parser.add_argument("--dac", action="store_true", help="I2C2 audio on address 0x18, GSI 20")
    parser.add_argument("--dac-sample-us", type=int, default=0, help="Experimental IRQ sampling period")
    parser.add_argument("--irq-trace", action="store_true", help="Trace PCI, IOAPIC writes and GSI transitions")
    parser.add_argument("--eoi-trace", action="store_true", help="Trace IOAPIC levels and EOI events")
    parser.add_argument("--ignition", type=int, choices=(0, 1), help="Send a valid KL15 record after restore")
    parser.add_argument("--speed-kmh", type=int, help="Step SPD_HMI_01 from zero and back")
    parser.add_argument("--tach-rpm", type=int, help="Step engine speed with needle tracking enabled")
    parser.add_argument("--step-ms", type=int, default=26000, help="Virtual ms since APP_RUN confirmation")
    parser.add_argument("--hold-ms", type=int, default=14000, help="Virtual ms before returning to zero")
    parser.add_argument("--lvds-lock-ms", type=int, default=0, help="Simulate the North10 carrier after N virtual ms")
    parser.add_argument("--ipu", action="store_true", help="Expose IPU4 PCI, memory translation and ISYS queues")
    parser.add_argument("--ipu-gsi21", action="store_true", help="Route IPU directly to test GSI 21")
    parser.add_argument("--ub940", action="store_true", help="Attach an FPD-Link receiver to I2C1 at 0x34")
    parser.add_argument("--lvds-gsi23", action="store_true", help="Route I2C1 directly to IOAPIC line 23")
    parser.add_argument("--lvds-irq-us", type=int, default=0, help="Optional I2C1 IRQ sample interval")
    parser.add_argument("--analog-irq-us", type=int, default=0, help="Sample I2C0 IRQ on GSI 22 at this interval")
    parser.add_argument("--csi-input", choices=("black", "recorded", "live"), help="Opt-in CSI video source")
    parser.add_argument("--csi-bgrx", action="store_true", help="Store CSI RGB888 as little-endian 0x00RRGGBB")
    parser.add_argument("--csi-video", action="store_true", help="Transport matching BrowserFpk BGRX rasters through IPU4")
    parser.add_argument("--csi-band", type=Path, help="Two unmodified RGBX lines for the recorded CSI control")
    parser.add_argument("--paired", action="store_true")
    parser.add_argument("--media", action="store_true", help="Enable the P3853 lab media source in paired mode")
    parser.add_argument("--live", action="store_true", help="Publish A1 locally while this guest is running")
    parser.add_argument("--vehicle-input", action="store_true", help="Accept speed and RPM from the local viewer")
    parser.add_argument("--clock-rome", action="store_true", help="Send local time in Europe/Rome")
    parser.add_argument("--italian", action="store_true", help="Send Italian as the user display language")
    parser.add_argument("--classic", action="store_true", help="Send the Classic design selection")
    parser.add_argument("--base-coding", action="store_true", help="Send the all-zero application coding record")
    parser.add_argument("--bap-audio", action="store_true", help="Send simulated AudioSD operating state over SPI")
    parser.add_argument("--audio-node", choices=AUDIOSD_NODE, help="Enable separate SPI installation and presence records")
    parser.add_argument("--mmi-equipment", choices=MMI_EQUIPMENT, help="Send SW0088 media equipment via L4C")
    parser.add_argument("--mfl", action="store_true", help="Accept steering wheel keys with --vehicle-input")
    parser.add_argument("--mfl-key", choices=sorted(MFL_KEYS), help="Send one wheel key at --step-ms")
    parser.add_argument("--display-trace", action="store_true", help="Trace display settings and wheel input")
    parser.add_argument("--record-changes", action="store_true", help="Keep 32 distinct live samples plus 24 per requested cycle, up to 128")
    parser.add_argument("--light", action="store_true", help="Drop the global GTF2 read observer")
    parser.add_argument("--gt-port", action="store_true", help="Enable indirect GT register access")
    parser.add_argument("--pipeline", action="store_true", help="Trace the first six direct primitives")
    parser.add_argument("--rect", action="store_true", help="Execute supported Gen9 rectangle operations")
    parser.add_argument("--eu", action="store_true", help="Run verified SIMD8 kernels and rasterize to the guest BO")
    parser.add_argument("--raster-workers", type=int, default=0,
                        help="Split large staged draws across 2..8 CPU workers, including the caller")
    parser.add_argument("--rcs-slice-us", type=int, default=0,
                        help="Return to the QEMU event loop between GPU draws after this virtual time budget")
    parser.add_argument("--rcs-resume-us", type=int, help="Virtual time between render slices in microseconds")
    parser.add_argument("--verify-plane", action="store_true", help="Compare 1,350 DMA pages and BGRX checksum per BO")
    parser.add_argument("--inspect-batch", action="store_true", help="Read queued state after a pending primitive")
    parser.add_argument("--capture", type=int, default=0, metavar="FRAMES", help="Record ESEL GLES calls and data")
    parser.add_argument("--synthetic", action="store_true", help="Use QTest without booting SW0088")
    parser.add_argument("--clip-test", action="store_true", help="Exercise synthetic triangles with local SW0088 kernels")
    parser.add_argument("--spi-test", action="store_true", help="Verify the KSS and AudioSD SPI1 bench with QTest")
    parser.add_argument("--flow", help="Record a bounded SW0088 graphics block trace after this PC label")
    parser.add_argument("--app-trace", action="store_true", help="Trace application queues, handlers and locks")
    parser.add_argument("--qemu", type=Path, default=board.QEMU)
    args = parser.parse_args()
    if args.clip_test and not (args.synthetic and args.rect and args.eu):
        parser.error("--clip-test requires --synthetic --rect --eu")
    if args.spi_test and not args.synthetic:
        parser.error("--spi-test requires --synthetic")
    if args.raster_workers and not (args.eu and 2 <= args.raster_workers <= 8):
        parser.error("--raster-workers requires --eu and a total of 2..8 workers")
    if args.rcs_slice_us and not (args.eu and 1 <= args.rcs_slice_us <= 1000000):
        parser.error("--rcs-slice-us requires --eu and a budget of 1..1000000 microseconds")
    if args.rcs_resume_us is not None and not (args.rcs_slice_us and 1 <= args.rcs_resume_us <= 100000):
        parser.error("--rcs-resume-us requires a slice budget and a delay of 1..100000 microseconds")
    if args.require_render and (args.synthetic or not args.eu or not args.verify_plane or
                                not 0 < args.require_render <= args.duration):
        parser.error("--require-render requires --eu --verify-plane and 1..duration firmware seconds")
    if args.live and (not args.eu or args.synthetic):
        parser.error("--live requires --eu on a firmware run")
    if args.media and (not args.paired or args.synthetic):
        parser.error("--media requires --paired on a firmware run")
    if args.vehicle_input and (not args.live or args.spi != "run" or args.ignition != 1
                               or args.speed_kmh is not None or args.tach_rpm is not None):
        parser.error("--vehicle-input requires --live --spi run --ignition 1 without scheduled steps")
    if args.record_changes and not args.live:
        parser.error("--record-changes requires --live")
    if (args.clock_rome or args.italian or args.classic or args.base_coding or args.bap_audio
            or args.mfl_key or args.mmi_equipment) and (
            args.spi != "run" or args.ignition != 1 or args.synthetic):
        parser.error("Display settings require --spi run --ignition 1 with the firmware")
    if args.mfl and not args.vehicle_input:
        parser.error("--mfl requires --vehicle-input")
    if args.spi_test and args.audio_node not in (None, "configured", "catalog"):
        parser.error("--spi-test needs configured or catalog")
    if args.audio_node and not args.spi_test and (not args.bap_audio or args.mmi_equipment not in ("audio", "all")):
        parser.error("--audio-node requires --bap-audio and Audio equipment")
    if args.mfl_key and (args.vehicle_input or not 0 <= args.step_ms <= 240000):
        parser.error("--mfl-key requires a scheduled step, with 0..240000 virtual ms and no live input")
    if not 0 <= args.lvds_lock_ms <= 240000:
        parser.error("--lvds-lock-ms requires 0..240000 virtual ms")
    if args.lvds_gsi23 and not args.ub940:
        parser.error("--lvds-gsi23 requires --ub940")
    if not 0 <= args.lvds_irq_us <= 1000000 or args.lvds_irq_us and not args.lvds_gsi23:
        parser.error("--lvds-irq-us requires --lvds-gsi23 and 0..1000000 microseconds")
    if not 0 <= args.analog_irq_us <= 1000000 or args.analog_irq_us and not args.ub940:
        parser.error("--analog-irq-us requires --ub940 and 0..1000000 microseconds")
    if args.csi_input and not (args.ipu and args.ub940 and args.lvds_lock_ms):
        parser.error("--csi-input requires --ipu --ub940 and an explicit carrier")
    if args.ipu_gsi21 and not args.ipu:
        parser.error("--ipu-gsi21 requires --ipu")
    if args.csi_input == "live" and not (args.live and args.paired):
        parser.error("Live CSI requires --live and --paired")
    if args.require_capture and (args.csi_input != "live" or not args.require_render):
        parser.error("--require-capture requires live CSI and --require-render")
    if args.require_composite and not (args.require_capture and args.csi_video and args.record_changes and args.display_trace):
        parser.error("--require-composite requires --require-capture --csi-video --record-changes --display-trace")
    if args.require_cycles < 0 or (args.require_cycles and not args.require_composite):
        parser.error("--require-cycles needs a nonnegative cycle count and --require-composite")
    if args.csi_bgrx and not args.csi_input:
        parser.error("--csi-bgrx requires --csi-input")
    if args.csi_video and (not args.csi_bgrx or (not args.synthetic and args.csi_input != "live")):
        parser.error("--csi-video requires --csi-bgrx with live CSI or QTest")
    if (args.csi_input == "recorded") != bool(args.csi_band):
        parser.error("--csi-band is required only with --csi-input recorded")
    if args.synthetic and args.csi_input not in (None, "black"):
        parser.error("CSI QTest requires --csi-input black")
    if args.speed_kmh is not None or args.tach_rpm is not None:
        if args.spi != "run" or args.ignition != 1 or args.synthetic:
            parser.error("Vehicle signals require --spi run --ignition 1 with the firmware")
        if not (0 <= (args.speed_kmh or 0) <= 300 and 0 <= (args.tach_rpm or 0) <= 8000 and
                0 <= args.step_ms <= 240000 and 0 < args.hold_ms <= 240000):
            parser.error("Expected 0..300 km/h, 0..8000 RPM and intervals up to 240000 ms")
    if not 0 <= args.capture <= 12000:
        parser.error("--capture requires 0..12000 frames")
    if args.ignition is not None and args.spi not in ("comm", "run"):
        parser.error("--ignition requires --spi comm or run")
    if not 0 <= args.dac_sample_us <= 1000000 or args.dac_sample_us and not args.dac:
        parser.error("--dac-sample-us requires --dac and 0..1000000 microseconds")
    args.qemu = args.qemu.resolve(strict=True)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,50}",args.name) or not 5 <= args.duration <= 240:
        parser.error("Provide a new run name and 5..240 seconds")
    os.umask(0o077)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, board.interrupted)
    (ROOT/"runs").mkdir(parents=True,exist_ok=True)
    with (ROOT/"experiment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        output = ROOT/"runs"/args.name
        output.mkdir()
        print(output, flush=True)
        with tempfile.TemporaryDirectory(prefix="j285-lab-",dir="/tmp") as work:
            with (output/"report.txt").open("x",buffering=1) as report, redirect_stdout(report):
                (gpu_fixture if args.synthetic else experiment)(args, output, Path(work))


if __name__ == "__main__":
    main()
