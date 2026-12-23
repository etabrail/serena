// Observe the first value-graph insertion at each power of two.
// The hook runs only in a disposable scale probe. Do not retain keys or values.
const fs = require('node:fs')
const insert = Map.prototype.set
let next = 1024
Map.prototype.set = function (key, value) {
    const result = insert.call(this, key, value)
    if (this.size >= next && typeof key === 'string' && /#\d+$/.test(key) && value?.id === key) {
        next *= 2
        const site = new Error().stack.split('\n')[2].trim()
        const sample = { entries: this.size, heapBytes: process.memoryUsage().heapUsed, site }
        fs.appendFileSync(process.env.TOY_GRAPH_LOG, JSON.stringify(sample) + '\n')
    }
    return result
}
