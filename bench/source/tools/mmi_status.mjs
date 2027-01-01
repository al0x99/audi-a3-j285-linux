// Read-only RUDI checks against the local VM. Never print contact or device data.
import { setTimeout as delay } from 'node:timers/promises'
import { readFileSync } from 'node:fs'

const services = ['/ui', '/sound', '/perceivablecontext', '/system', '/addressbook', '/personalisation']
const check = process.argv.includes('--check')
const list = process.argv.includes('--services')
const vehicle = process.argv.includes('--vehicle')
const cockpit = process.argv.includes('--cockpit')
const mcp = process.argv.includes('--mcp')
const j285 = process.argv.includes('--j285')
const viewerPort = j285 ? 3856 : 3853
const bridgePort = j285 ? 14716 : 14713
const cluster = process.argv.includes('--cluster') || j285
const profile = cockpit && cluster ? await displayPeer() : {}
const media = process.argv.includes('--media') || profile.media
const radio = process.argv.includes('--radio') || media || profile.radio
const resources = [
  ['/ui', '/transitions'], ['/ui', '/issuers'],
  ['/perceivablecontext', '/displayelements'], ['/perceivablecontext', '/locks'],
  ['/sound', '/activevolumes'], ['/sound', '/toneplayers'], ['/sound', '/status'], ['/sound', '/settings'],
  ['/system', '/resettables'], ['/system', '/dialogdisablersContinuous'],
  ['/system', '/dialogdisablers'], ['/system', '/speechassistants'],
  ['/personalisation', '/actions'], ['/personalisation', '/personalisables'], ['/addressbook', '/contacts'],
  ['/addressbook', '/profiles'], ['/system', '/components'], ['/navi', '/appstates'],
  ['/language', '/components'], ['/map', '/renderers'], ['/map', '/viewinfos'], ['/mcpdisplaymanager', '/'],
  ['/entertainmentcontrol', '/targets'], ['/entertainmentcontrol', '/groups'], ['/entertainmentcontrol', '/sources'],
  ['/entertainmentcontrol', '/activemediagroups'], ['/media', '/browserlistentries'],
  ['/radio', '/tuners'], ['/radio', '/stations'], ['/radio', '/tunersettings'],
  ['/media', '/aspectratios'], ['/media', '/playerupdatehandles'], ['/media', '/players'],
  ['/media', '/playviewentries'], ['/media', '/browsers'], ['/media', '/displaysettings'],
  ['/smartphoneintegration', '/devices'], ['/smartphoneintegration', '/player'],
  ['/smartphoneintegration', '/displayconfiguration'], ['/smartphoneintegration', '/applicationStates'],
  ['/phone', '/'], ['/bluetooth', '/'], ['/connectivity', '/'], ['/maintenance', '/'],
]
const vehiclePaths = vehicle
  ? Object.entries(JSON.parse(readFileSync(new URL('./mmi_vehicle.json', import.meta.url), 'utf8')))
  : []
const displayRoutes = ['/', '/displays', '/displayables', '/layerConfig']
const requests = mcp ? [
  ...displayRoutes.map(path => ['/mcpdisplaymanager', path]),
  ['/mcppopupmanager', '/Driver_Display'], ['/mcppopupmanager', '/Cluster_Display'],
  ['/mcpinputmanager', '/keyhighlightings'],
  ['/vehicleinformation', '/vehicleData', { search: { name: 'general' }, autosubscribe: false }],
  ['/power', '/clamps'], ['/power', '/mmistates'], ['/power', '/displays'],
  ['/language', '/system'],
] : cockpit ? [
  ...(cluster ? [['/kombisync', '/kombidisplayrequests']] : []),
  ['/kombisync', '/mmidisplaystatuses'], ['/kombisync', '/mmidisplayrequests'],
  ['/kombisync', '/mmidisplayresponses'], ['/kombisync', '/kombidisplayresponses'],
  ['/display', '/icMainContents'],
  ['/display', '/icContentConfigurations'], ['/display', '/instrumentClusterSettings'],
  ['/display', '/boardComputerItems'], ['/displayspeed', '/speeds'],
  ['/drivingstate', '/vehicleDrivings'],
] : vehicle ? vehiclePaths.flatMap(([name, path]) => {
  const root = ['/' + name, '/']
  return path ? [root, ['/' + name, path]] : [root]
}) : list ? [['/registry', '/', { pattern: '/.*' }]] : [
  ...services.map(service => [service, '/']),
  ['/ui', '/displays'], ['/perceivablecontext', '/displays'],
  ...(check ? resources : []),
]
const wait = process.argv.includes('--wait')
const phoneResources = ['/calls', '/devices', '/participants', '/recentcalls', '/ringtonepreviews', '/volumesettings']
if (media) {
  requests.push(['/entertainmentcontrol', '/sources'], ['/media', '/players'], ['/phone', '/'], ['/media', '/'])
  if (cockpit) requests.push(['/addressbook', '/'])
}
if (radio) requests.push(['/radio', '/stations'])
const deadline = performance.now() + (wait ? (radio ? 150000 : 110000) : 0)

async function displayPeer() {
  try {
    const res = await fetch(`http://127.0.0.1:${viewerPort}/cluster`, { signal: AbortSignal.timeout(1600) })
    if (res.ok) {
      const peer = await res.json()
      if (!j285 || peer?.native === true) return peer
    }
  } catch {
    // The local viewer may still be starting.
  }
  return { ready: false }
}

function probe() {
  return new Promise(resolve => {
    const ws = new WebSocket(`ws://127.0.0.1:${bridgePort}/`, {
      headers: { Origin: `http://127.0.0.1:${viewerPort}` },
    })
    const results = new Map()
    const sent = new Set()
    const timer = setTimeout(finish, 3000)
    function finish() {
      clearTimeout(timer)
      resolve(results)
      if (ws.readyState < WebSocket.CLOSING) ws.close()
    }
    ws.onerror = ws.onclose = finish
    function retrieve(index, body = {}) {
      const [service, path] = requests[index]
      sent.add(index + 1)
      ws.send(JSON.stringify({
        type: 'actionRequest', requestId: index + 1, command: 'retrieve',
        service, path, body, headers: null,
      }))
    }
    ws.onopen = () => requests.forEach(([, path, body], index) => {
      if (path === '/contacts') results.set(index + 1, { skipped: 'private data' })
      else if (path !== '/playviewentries' && path !== '/browserlistentries') retrieve(index, body)
    })
    ws.onmessage = event => {
      let msg
      try {
        msg = JSON.parse(event.data)
      } catch {
        finish()
        return
      }
      if (!msg || !sent.has(msg.requestId)) return
      const request = requests[msg.requestId - 1]
      if (!request || msg.service !== request[0] || !['actionError', 'actionResponse'].includes(msg.type)) return
      if (results.has(msg.requestId)) return
      results.set(msg.requestId, msg)
      if (list && msg.type === 'actionResponse') {
        ws.send(JSON.stringify({ type: 'abortRequest', requestId: msg.requestId, service: '/registry' }))
      }
      if (check && request[1] === '/browsers') {
        const index = requests.findIndex(([, path]) => path === '/browserlistentries')
        const browser = msg.statusCode === 200 && Array.isArray(msg.body?.data)
          ? msg.body.data.find(b => b?.id && (b.syncReadyForFileSystem === true || b.syncReadyForMetaData === true)) : null
        if (browser) retrieve(index, { offset: 0, limit: 1, search: { browserId: browser.id } })
        else results.set(index + 1, { skipped: 'no ready media browser' })
      }
      if (check && request[1] === '/players') {
        const index = requests.findIndex(([, path]) => path === '/playviewentries')
        const player = Array.isArray(msg.body?.data)
          ? msg.body.data.find(p => p?.id && p.numberOfPlayviewListEntries != null) : null
        if (player) retrieve(index, { offset: 0, limit: 20, search: { playerId: player.id } })
        else results.set(index + 1, { skipped: 'no active playview' })
      }
      if (results.size === requests.length) finish()
    }
  })
}

let previous = ''
while (true) {
  const results = await probe()
  if (mcp) {
    const responses = requests.map(([service, path], index) => {
      const message = results.get(index + 1)
      const ok = message?.type === 'actionResponse' && message.statusCode === 200
      if (!ok && service === '/mcpdisplaymanager') console.log(message?.statusCode ?? 'timeout', service + path)
      return ok ? message.body : null
    })
    const [directory, displayInfo, sceneInfo, layers, centerPopups, clusterPopups, highlights,
      vehicleInfo, clamps, mmiStates, displays, language] = responses
    const screens = displayInfo?.infoForAllDisplays
    const elements = sceneInfo?.infoForAllDisplayables
    if (![directory, screens, elements, layers].every(Array.isArray) ||
        !displayRoutes.slice(1).every(path => directory.includes(path))) {
      console.error('Gestore video non disponibile sul banco ' + viewerPort)
      process.exitCode = 1
      break
    }
    const driver = screens.find(s => s?.id === 0 && s.name === 'Driver_Display')
    const width = driver?.resolution?.width
    const height = driver?.resolution?.height
    const active = elements.filter(e => e?.is_active === true).length
    const visible = elements.filter(e => e?.is_visible === true).length
    const browser = elements.find(e => e?.name === 'Displayable_Browser_Driver')
    console.log(`P3853 ARM64 · gestore video centrale · banco ${viewerPort}`)
    console.log(`Display logici ${screens.length} · configurazioni ${layers.length}`)
    console.log(`Driver_Display ${width ?? '?'} × ${height ?? '?'} · connettore virtuale ${driver?.terminal ?? '?'}`)
    console.log(`Elementi ${elements.length} · attivi ${active} · visibili ${visible}`)
    console.log('Browser Audi sul piano nativo', browser?.is_visible === true ? 'visibile' :
      browser?.is_visible === false ? 'non visibile' : 'non indicato')
    console.log(Array.isArray(centerPopups) && Array.isArray(clusterPopups)
      ? `Popup configurati · centrale ${centerPopups.length} · quadro ${clusterPopups.length}`
      : 'Gestore popup non disponibile')
    console.log(Array.isArray(highlights?.highlightedKeys)
      ? `Gestore input attivo · tasti evidenziati ${highlights.highlightedKeys.length}`
      : 'Gestore input non disponibile')
    const steering = vehicleInfo?.data?.find(row => row?.name === 'general')?.steering
    const general = requests.findIndex(([service]) => service === '/vehicleinformation')
    const simulated = results.get(general + 1)?.headers?.['X-MMI-Source'] === 'P3853+bench-leftHandDrive'
    if (steering) {
      const side = { leftHandDrive: 'sinistra', rightHandDrive: 'destra' }[steering] || steering
      console.log('Posizione volante', side, simulated ? '· simulata' : '· servizio Audi')
    }
    if (Array.isArray(clamps?.data)) {
      const power = name => ({ true: 'on', false: 'off' })[clamps.data.find(c => c.name === name)?.isActive] ?? '?'
      const mmi = mmiStates?.data?.find(s => s.name === 'Main')?.state ?? '?'
      const panel = displays?.data?.find(s => s.name === 'Display1')?.state ?? '?'
      console.log(`Accensione simulata · KL15 ${power('Clamp_15')} · S ${power('Clamp_S')} · MMI ${mmi} · centrale ${panel}`)
    }
    const locale = language?.data?.[0]?.currentSystemLanguage
    if (locale) console.log('Lingua del sistema Audi', locale)
    if (width !== 1540 || height !== 720 || !layers.some(l => l?.layersForDisplay?.display?.id === driver?.id) ||
        !elements.length || !browser) process.exitCode = 2
    break
  }
  const peer = cluster ? await displayPeer() : null
  const stations = radio && results.get(requests.length)?.body?.data
  const fm = Array.isArray(stations) ? stations.filter(s => s?.list === 'FM' &&
    [1, 2, 3].some(n => s.name === 'Rai Radio ' + n && s.frequencyKhz === 90000 + n * 1000)) : []
  const stationCount = new Set(fm.map(s => s.frequencyKhz)).size
  const radioStatus = radio ? ` | FM virtuale ${stationCount}/3` : ''
  function items(path) {
    const data = results.get(requests.findIndex(([, name]) => path === name) + 1)?.body?.data
    return Array.isArray(data) ? data : []
  }
  const usb = media && items('/sources').find(s => s.type === 'USB' && s.relatedTargetType === 'MAIN' && s.deviceIndex === 0)
  const usbReady = usb?.mediaType === 'MASS_STORAGE_DEVICE' && ['ACTIVE', 'READY_FOR_ACTIVATION'].includes(usb.sourceState)
  const usbStatus = media ? ` | USB 1 virtuale ${usbReady ? usb.sourceState : 'in avvio'}` : ''
  // Only inspect resource names. No devices, contacts or calls are retrieved.
  function directory(service) {
    const reply = results.get(requests.findIndex(([s, p]) => s === service && p === '/') + 1)
    return reply?.statusCode === 200 && Array.isArray(reply.body) ? reply.body : []
  }
  const phone = directory('/phone')
  const published = phoneResources.filter(path => phone.includes(path)).length
  const phoneStatus = `Risorse telefono ${published}/${phoneResources.length}`
  const library = directory('/media')
  const browsable = ['/browsers', '/browserlistentries', '/playviewentries'].every(path => library.includes(path))
  const profiles = directory('/addressbook').includes('/profiles')
  const libraryStatus = 'Cartelle USB ' + (browsable ? 'disponibili' : 'in avvio')
  const profileStatus = 'Profili rubrica ' + (profiles ? 'disponibili' : 'in avvio')
  if (cockpit) {
    if (j285) console.log('Banco 3856 · firmware J285 0088 e MMI P3853')
    else console.log(peer?.ready ? 'MMI locale · ricevitore del quadro emulato' : 'MMI locale · display PC')
    if (j285 && peer?.ready) {
      console.log(`KombiSync sincronizzato | J285 ${peer.j285.beats} heartbeat | MMI ${peer.mmi.beats} heartbeat`)
    } else if (j285 && peer?.stale) {
      console.log('Campione J285 scaduto, verificare il monitor')
      process.exitCode = 1
    } else if (cluster && !peer?.ready) {
      console.log('KombiSync in attesa di uno stato aggiornato')
      process.exitCode = 1
    }
    if (j285 && peer && !peer.stale) {
      const video = {
        uniform: peer.gpu?.rgb === 0 ? 'nero' : 'uniforme', pixels: 'con pixel diversi', off: 'spento',
        unsupported: 'formato non supportato', unmapped: 'memoria video non mappata',
      }
      console.log('Video J285', video[peer.scanout] ?? 'non disponibile', '| ESEL ARM64 del MMI', peer.esel?.ready ? 'attivo' : 'inattivo')
      for (const [label, display] of [['MMI', peer.mmi?.display], ['J285', peer.j285?.display]]) {
        if (display) console.log(`Seriale ${label} | stato ${display.state} | contesto ${display.context} | vista ${display.view} | focus ${display.focus}`)
      }
      const { startup } = peer
      if (startup?.hmiTimeout) console.log('HMI originale J285 | tempo di avvio scaduto')
      if (startup?.hmiRuntimeTimeout) console.log('HMI originale J285 | timeout durante il funzionamento')
      if (startup?.audioTimeout) console.log('Audio J285 | tempo di avvio scaduto')
      if (startup?.missingAlive?.length) console.log('Servizi J285 senza risposta |', startup.missingAlive.join(', '))
      if (startup?.pcmOpenFailed) console.log('Audio J285 | apertura del dispositivo PCM fallita')
      if (startup?.displayInitFailed || startup?.contextFailed) console.log('J285 | inizializzazione grafica fallita')
      if (startup?.sceneErrors?.length) console.log('Scene con errori di lettura |', startup.sceneErrors.join(', '))
      const exceptions = startup?.exceptions?.filter(task => !startup.stopped?.includes(task))
      if (exceptions?.length) console.log('Eccezioni grafiche |', exceptions.join(', '))
      if (startup?.stopped?.length) console.log('Processi grafici arrestati |', startup.stopped.join(', '))
    } else if (peer?.ready) {
      console.log(`KombiSync sincronizzato | VM ${peer.elapsed}s | ${peer.beats} heartbeat | ${peer.data} messaggi`)
      console.log(`Ultime sequenze | invio ${peer.sent} | risposta ${peer.answered} | stato coerente ${peer.observed}`)
      console.log('Rotella', peer.focus === 8 ? 'MMI' : peer.focus === 1 ? 'Quadro' : 'in attesa')
      if (peer.sent !== peer.answered || peer.sent !== peer.observed) process.exitCode = 1
    }
    const contexts = { 176: 'Quadro', 32: 'Audio', 48: 'Telefono', 16: 'Navigazione' }
    const views = { 1: 'grandi', 2: 'piccoli' }
    requests.forEach(([service, path], index) => {
      const msg = results.get(index + 1)
      if (path === '/') {
        const [message, ready] = {
          '/phone': [phoneStatus, published === phoneResources.length],
          '/media': [libraryStatus, browsable],
          '/addressbook': [profileStatus, profiles],
        }[service]
        console.log(message)
        if (!ready) process.exitCode = 1
        return
      }
      const data = msg?.body?.data
      if (msg?.type !== 'actionResponse' || msg.statusCode !== 200 || !Array.isArray(data)) {
        console.log(msg?.statusCode ?? 'timeout', service + path, 'unavailable')
        process.exitCode = 1
      } else if (path === '/mmidisplaystatuses') {
        const status = data[0]
        const context = status?.context
        const view = status?.coreData?.viewsize
        if (!Number.isInteger(context) || !Number.isInteger(view)) {
          console.log('KOMBI status unavailable')
          process.exitCode = 1
        } else {
          console.log(`MMI ${contexts[context] ?? 'altro'} (${context}) | quadranti dichiarati ${views[view] ?? 'n.d.'} (${view})`)
          if (peer?.ready && (status.state !== 3 || peer.state !== status.state ||
              context !== peer.context || view !== peer.view)) {
            console.log('MMI in attesa dello stato attivo corrispondente')
            process.exitCode = 1
          }
        }
      } else if (path === '/stations') {
        console.log(`FM virtuale ${stationCount}/3 | ${fm.find(s => s.isSelected)?.name ?? 'nessuna Rai selezionata'}`)
        if (stationCount !== 3) process.exitCode = 1
      } else if (path === '/sources') {
        console.log(usbStatus.slice(3))
        if (!usbReady) process.exitCode = 1
      } else if (path === '/players') {
        const player = data.find(p => p.id && p.id === usb?.player?.id)
        if (usb?.sourceState === 'ACTIVE') {
          if (!player) process.exitCode = 1
          const position = Number.isInteger(player?.currentPlaytime) ? player.currentPlaytime : '?'
          const count = player?.numberOfPlayviewListEntries ?? 0
          console.log(`Lettore USB ${player?.playbackState ?? 'in attesa'} | ${position}s | ${count} brani`)
        }
      } else if (path === '/kombidisplayrequests') {
        const request = data.at(-1)
        const context = contexts[request?.context] ?? 'nessuno'
        const view = views[request?.coreData?.viewsize] ?? 'n.d.'
        if (request?.context && Number.isInteger(request.sessionId)) {
          console.log(`Ultima richiesta del quadro | ${context} | quadranti ${view} | sessione ${request.sessionId}`)
        } else console.log('Nessuna richiesta di contesto dal quadro')
        if (!j285 && peer?.ready && peer.sent > 0 && (request?.context !== peer.context || request?.coreData?.viewsize !== peer.view)) {
          console.log('Lo stato attuale del display differisce dall’ultima richiesta del quadro')
        }
      } else if (service === '/kombisync' && data.length === 1) {
        const { context, sessionId } = data[0] ?? {}
        const number = value => Number.isInteger(value) ? value : 'n.d.'
        console.log('200', service + path, 'context=' + number(context), 'session=' + number(sessionId))
      } else {
        console.log('200', service + path, 'items=' + data.length)
      }
    })
    break
  }
  if (vehicle) {
    let directories = 0, resources = 0, populated = 0, empty = 0
    requests.forEach(([service, path], index) => {
      const msg = results.get(index + 1)
      const success = msg?.type === 'actionResponse' && msg.statusCode === 200
      const items = path === '/' ? msg?.body : msg?.body?.data
      if (!success || !Array.isArray(items)) {
        console.log(msg?.statusCode ?? 'timeout', service + path, success ? 'unexpected body' : 'unavailable')
      } else if (path === '/') {
        directories++
        resources += items.length
        console.log('200', service + path, 'resources=' + items.length)
      } else {
        if (items.length) populated++
        else empty++
        console.log('200', service + path, 'items=' + items.length)
      }
    })
    const total = vehiclePaths.length
    const samples = requests.length - total
    console.log(`RUDI vehicle: ${directories}/${total} directories | ${resources} resources listed`)
    console.log(`Samples: ${populated} with data | ${empty} empty | ${samples - populated - empty} failed`)
    if (!directories) process.exitCode = 1
    else if (directories !== total || populated + empty !== samples) process.exitCode = 2
    break
  }
  if (list) {
    const registry = results.get(1)
    if (registry?.statusCode !== 200 || !Array.isArray(registry.body)) {
      console.error('RUDI registry unavailable')
      process.exitCode = 1
      break
    }
    const paths = new Set(registry.body.filter(e => e?.updateType === 'ADDED' && e.element?.path)
      .map(e => e.element.path))
    console.log(`RUDI registry: ${paths.size}`)
    for (const path of [...paths].sort()) console.log(path)
    break
  }
  const available = services.filter((service, i) => {
    const msg = results.get(i + 1)
    return msg?.statusCode === 200 && Array.isArray(msg.body) && msg.body.length > 0
  })
  const displays = results.get(services.length + 1)
  const context = results.get(services.length + 2)
  const domain = context?.statusCode === 200 && Array.isArray(context.body?.data)
    ? context.body.data.find(d => d.name === 'MAIN')?.domain : undefined
  const main = displays?.statusCode === 200 && Array.isArray(displays.body?.data)
    ? displays.body.data.find(d => d.displayName === 'main') : undefined
  const ready = main?.isReadyForVisualisation === true && Boolean(domain)
  const link = cluster ? (peer?.ready ? ' | KombiSync sincronizzato' : ' | KombiSync in avvio') : ''
  const extra = media ? [phoneStatus, profileStatus, libraryStatus] : check ? [phoneStatus] : []
  const status = [`RUDI base ${available.length}/${services.length} ${available.join(' ')} | ${main?.name ?? 'display unavailable'} | ${ready ? 'ready' : 'not ready'} | ${domain ?? 'no context'}${link}${radioStatus}${usbStatus}`, ...extra].join(' | ')
  if (status !== previous) console.log(j285 ? 'Banco J285 3856 | ' + status : status)
  if (check) {
    let ok = 0
    let skipped = 0
    const state = value => typeof value === 'string' && /^[A-Z0-9_]{1,64}$/.test(value) ? value : 'UNKNOWN'
    requests.forEach(([service, path], index) => {
      const msg = results.get(index + 1)
      const count = Array.isArray(msg?.body) ? msg.body.length : msg?.body?.total
      const reason = service === '/sound' && path === '/activevolumes'
        ? msg?.body?.data?.[0]?.disableReason : service === '/sound' && path === '/status'
          ? msg?.body?.data?.[0]?.status : undefined
      if (msg?.skipped) {
        skipped++
        console.log('SKIP', service + path, msg.skipped)
        return
      }
      if (msg?.type === 'actionResponse' && msg.statusCode === 200) ok++
      console.log([msg?.statusCode ?? 'timeout', service + path,
        Number.isInteger(count) ? `items=${count}` : '', reason].filter(Boolean).join(' '))
      // Avoid printing device names, locations, URIs or identifiers.
      if (service === '/media' && path === '/players' && msg?.statusCode === 200 && Array.isArray(msg.body?.data)) {
        const number = value => Number.isFinite(value) && value >= 0 ? value : 'UNKNOWN'
        for (const [index, player] of msg.body.data.entries()) {
          console.log('  Player', index + 1, state(player?.playbackState), 'currentPlaytime',
            number(player?.currentPlaytime), 'totalPlayTime', number(player?.totalPlayTime),
            'entries', number(player?.numberOfPlayviewListEntries))
        }
      }
      if (path === '/activemediagroups' && msg?.statusCode === 200 && Array.isArray(msg.body?.data)) {
        for (const group of msg.body.data) console.log('  Last media group', state(group?.groupType))
      }
      if (path === '/browsers' && msg?.statusCode === 200 && Array.isArray(msg.body?.data)) {
        const flag = value => typeof value === 'boolean' ? value : 'UNKNOWN'
        for (const browser of msg.body.data) {
          console.log('  Browser filesystem', flag(browser?.syncReadyForFileSystem),
            'metadata', flag(browser?.syncReadyForMetaData), 'source', browser?.currentSource != null)
        }
      }
      if (service === '/navi' && path === '/appstates' && msg?.statusCode === 200 && Array.isArray(msg.body?.data)) {
        for (const app of msg.body.data) {
          const progress = Number.isFinite(app?.initializationProgress) ? app.initializationProgress : 'UNKNOWN'
          console.log('  Navigation', state(app?.state), 'mapUpdateState', state(app?.mapUpdateState),
            'initializationProgress', progress)
        }
      }
      if (service === '/entertainmentcontrol' && path === '/sources' && Array.isArray(msg?.body?.data)) {
        for (const source of msg.body.data) {
          console.log('  Source', state(source?.type), state(source?.sourceState), state(source?.activationState))
        }
      }
    })
    // The cockpit follows MAIN's active group, not the last Media/TV selection.
    function rows(path) {
      const index = requests.findIndex(([service, resource]) =>
        service === '/entertainmentcontrol' && resource === path)
      const reply = results.get(index + 1)
      return reply?.statusCode === 200 && Array.isArray(reply.body?.data) ? reply.body.data : null
    }
    const targets = rows('/targets')
    const groups = rows('/groups')
    const sources = rows('/sources')
    const target = targets?.find(t => t?.type === 'MAIN')
    const group = groups?.find(g => g?.relatedTargetType === 'MAIN' && g.id && g.id === target?.activeGroup?.id)
    const source = sources?.find(s => s?.id && s.id === group?.activeSource?.id)
    if (!targets || !groups || !sources) console.log('Cockpit MAIN: incomplete RUDI data')
    else if (!target) console.log('Cockpit MAIN: missing target')
    else if (!group) console.log('Cockpit MAIN:', target.activeGroup?.id ? 'unresolved group' : 'no active group')
    else console.log('Cockpit MAIN:', state(group.type), 'initializing', group.initializing === true,
      '|', source ? [state(source.type), state(source.sourceState), state(source.activationState)].join(' ') : 'no resolved source')
    console.log(`RUDI 200: ${ok}/${requests.length} | failed: ${requests.length - ok - skipped} | skipped: ${skipped}`)
    if (ok + skipped !== requests.length) process.exitCode = 2
  }
  // A cold start must work before the browser has been opened.
  const mediaReady = usbReady && browsable && profiles && published === phoneResources.length
  if ((!cluster || peer?.ready) && (!radio || stationCount === 3) && (!media || mediaReady) && available.length === services.length &&
      (wait || (main?.name === 'Audi_Driver_Display' && ready))) break
  if (performance.now() >= deadline) {
    process.exitCode = 1
    break
  }
  previous = status
  await delay(3000)
}
