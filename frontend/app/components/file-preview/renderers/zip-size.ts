/**
 * The size a zip file says it has once unpacked, read from its central directory without unpacking anything.
 * 0 for a file that is no zip, or whose directory cannot be read.
 */
export function declaredUnpackedBytes(buffer: ArrayBuffer): number {
  const view = new DataView(buffer);
  // The end record is 22 bytes and a comment of up to 65,535 behind it.
  let end = view.byteLength - 22;
  const first = Math.max(0, end - 0xffff);
  while (end >= first && view.getUint32(end, true) !== 0x06054b50) end--;
  if (end < first) return 0;
  // Counted back from the end record: right also for a file with bytes in front of the zip.
  let at = end - view.getUint32(end + 12, true);
  if (at < 0 || view.getUint32(at, true) !== 0x02014b50) at = view.getUint32(end + 16, true);

  let total = 0;
  while (at + 46 <= end && view.getUint32(at, true) === 0x02014b50) {
    const nameLength = view.getUint16(at + 28, true);
    const extraLength = view.getUint16(at + 30, true);
    total += entrySize(view, at, at + 46 + nameLength, extraLength, end);
    at += 46 + nameLength + extraLength + view.getUint16(at + 32, true);
  }
  return total;
}

/** An entry's unpacked size; a zip64 entry keeps it as the first value of its extra field 1. */
function entrySize(view: DataView, entry: number, extra: number, extraLength: number, end: number): number {
  const size = view.getUint32(entry + 24, true);
  if (size !== 0xffffffff) return size;
  const extraEnd = Math.min(extra + extraLength, end);
  for (let at = extra; at + 12 <= extraEnd; at += 4 + view.getUint16(at + 2, true)) {
    if (view.getUint16(at, true) === 1) return Number(view.getBigUint64(at + 4, true));
  }
  return size;
}
