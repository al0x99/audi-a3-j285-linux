// Optional source at the input of the P3853 lab transport. The firmware owns A1.
function playerFailure(stage) {
  return error => { throw new Error(stage + ': ' + error.name, {cause: error}); };
}

async function localPicture(instance, signal) {
  const res = await fetch('/lab/projection', {
    cache: 'no-store', signal, mode: 'same-origin', redirect: 'error',
    headers: {'X-MMI-Frame': 'J285', 'X-J285-Instance': instance}
  }).catch(playerFailure('get'));
  if (res.status === 204) return null;
  const stamp = res.headers.get('X-Lab-Projection');
  if (!res.ok || !/^(video|navigation|phone):[0-9]+:[0-9]+$/.test(stamp)) {
    throw Error('Invalid local projection');
  }
  const bgr = new Uint8Array(await res.arrayBuffer().catch(playerFailure('read')));
  if (bgr.length !== 539 * 384 * 3) throw Error('Bad player image size');
  const pixels = new Uint8Array(WIDTH * HEIGHT * 4);
  let at = 0;
  for (let y = 206; y < 590; y++) {
    let dest = (y * WIDTH + 691) * 4;
    for (let x = 691; x < 1230; x++, dest += 4) {
      pixels[dest] = bgr[at++];
      pixels[dest + 1] = bgr[at++];
      pixels[dest + 2] = bgr[at++];
    }
  }
  return {stamp, pixels, bgr};
}
