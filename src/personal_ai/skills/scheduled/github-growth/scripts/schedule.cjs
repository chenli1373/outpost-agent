// Decimal strings preserve 64-bit identifiers and counts across the JSON boundary.
const { current, baselines, limit } = require('/inputs/input.json')
for (const [index, previous] of baselines.entries()) {
  const start = new Map(previous)
  const rows = []
  for (const [id, count] of current) {
    if (start.has(id)) rows.push({ id, delta: BigInt(count) - BigInt(start.get(id)) })
  }
  if (!rows.length) continue
  rows.sort((a, b) => {
    const diff = b.delta - a.delta || BigInt(a.id) - BigInt(b.id)
    return diff < 0n ? -1 : diff > 0n ? 1 : 0
  })
  console.log(JSON.stringify({ index, ids: rows.slice(0, limit).map(row => row.id) }))
  return
}
console.log(JSON.stringify({ ids: [] }))
