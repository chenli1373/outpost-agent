const input = require('/inputs/input.json')
if (Object.hasOwn(input, 'day')) {
  planPages(input.day)
} else {
  rankGrowth(input)
}

function planPages(day) {
  const today = Date.parse(`${day}T00:00:00Z`)
  const before = days => new Date(today - days * 86400000).toISOString().slice(0, 10)
  const ages = [30, 180, 730, 1825]
  const ranges = [`>=${before(ages[0])}`]
  for (let i = 1; i < ages.length; i++) {
    ranges.push(`${before(ages[i])}..${before(ages[i - 1] + 1)}`)
  }
  ranges.push(`<${before(ages.at(-1))}`)
  const pages = []
  for (let page = 1; page <= 10; page++) {
    for (const created of ranges) pages.push({ created, page })
  }
  console.log(JSON.stringify({ pages }))
}

function rankGrowth({ current, baselines, limit }) {
  // Decimal strings preserve 64-bit identifiers and counts across the JSON boundary.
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
}
