/** Map a CSS client point through centered object-fit: contain to Main, or return null. */
export function mainPixel(frame, box, point) {
  if (frame?.screen !== 'main' || point?.screen !== 'main' ||
      frame.width !== 1280 || frame.height !== 720) return null;

  const { left, top, width, height } = box ?? {};
  const { clientX, clientY } = point;
  const values = [left, top, width, height, clientX, clientY];
  if (!values.every(v => Number.isFinite(v) && Math.abs(v) <= Number.MAX_SAFE_INTEGER) ||
      width <= 0 || height <= 0 || clientX < 0 || clientY < 0) return null;

  // Use the limiting axis for both conversions. A rounded fitted width can lose a pixel.
  const byWidth = width * frame.height <= height * frame.width;
  const css = byWidth ? width : height;
  const native = byWidth ? frame.width : frame.height;
  if (!Number.isFinite(native / css)) return null;

  function pixelAt(value, origin, size, pixels) {
    const fitted = pixels === native ? size : Math.min(size, css * pixels / native);
    const start = origin + (size - fitted) / 2;
    const end = origin + (size + fitted) / 2;
    if (value < start || value >= end) return null;

    const offset = value - (origin + size / 2);
    const pixel = Math.floor(pixels / 2 + offset * native / css);
    return Math.max(0, Math.min(pixels - 1, pixel));
  }

  const x = pixelAt(clientX, left, width, frame.width);
  const y = pixelAt(clientY, top, height, frame.height);
  return x === null || y === null ? null : { screen: 'main', x, y };
}
