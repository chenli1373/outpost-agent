const { day } = require('/inputs/input.json')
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
