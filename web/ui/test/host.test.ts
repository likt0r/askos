// The host bar (#16): key readings and memory per VM in one slim line at the foot of every
// page, an icon per device with its tooltip, readings over their threshold highlighted, and
// the link to the tiles with the 30-minute history on the System page.
import { flushPromises } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import { appendSample, barGroups, barReadings, hostSeries, sortReadings, sparkPoints, vmMemory } from '~/utils/host'
import { hostSample, ok, openPage, reading, useFreshApp } from './system-helpers'

const GIB = 1024 ** 3

describe('host readings (units)', () => {
  const readings = [
    reading('cpu.load', 'cpu_load', 12), reading('cpu.temp', 'cpu_temp', 55), reading('memory', 'memory', 40),
    reading('gpu0.temp', 'gpu_temp', 40), reading('nvme0n1.temp', 'nvme_temp', 75), reading('nvme1n1.temp', 'nvme_temp', 40),
    reading('gpu0.power', 'gpu_power', 30), reading('cpu.power', 'cpu_power', null),
  ]

  it('shows the key readings, and any other reading that is over its threshold', () => {
    expect(barReadings(readings as never).map(r => r.id)).toEqual(['cpu.load', 'cpu.temp', 'memory', 'gpu0.temp', 'nvme0n1.temp'])
  })

  it('groups the bar\'s readings by device, in the bar\'s order', () => {
    const groups = barGroups(barReadings(readings as never))
    expect(groups.map(g => [g.device, g.readings.map(r => r.id)])).toEqual([
      ['cpu', ['cpu.load', 'cpu.temp']], ['memory', ['memory']], ['gpu', ['gpu0.temp']], ['nvme', ['nvme0n1.temp']],
    ])
  })

  it('keeps the bar\'s order when a device comes twice (a reading of a newer backend sorts last)', () => {
    const groups = barGroups(sortReadings([reading('cpu.load', 'cpu_load', 12), reading('memory', 'memory', 40), reading('cpu.fan', 'cpu_fan', 99)] as never))
    expect(groups.map(g => [g.device, g.readings.map(r => r.id)])).toEqual([['cpu', ['cpu.load']], ['memory', ['memory']], ['cpu', ['cpu.fan']]])
  })

  it('shows the swap flow next to the swap use and flags it over its threshold', () => {
    const swap = [reading('swap_activity', 'swap_activity', 12), reading('gpu0.temp', 'gpu_temp', 40), reading('swap', 'swap', 5)]
    expect(sortReadings(swap as never).map(r => r.id)).toEqual(['swap', 'swap_activity', 'gpu0.temp'])
    expect(swap[0]).toMatchObject({ unit: 'MiB/s', threshold: 10, over: true })
  })

  it('sums the memory of the VMs, largest first', () => {
    const m = vmMemory({ work: { memory_bytes: 8 * GIB }, priv: { memory_bytes: 2 * GIB }, lab: { memory_bytes: 8 * GIB } })
    expect(m.rows.map(r => r.name)).toEqual(['lab', 'work', 'priv'])
    expect(m.total).toBe(18 * GIB)
  })

  it('keeps 30 minutes of history, newest last, and skips a repeated sample', () => {
    let history = [{ time: 100, values: { a: 1 }, vms: {} }]
    history = appendSample(history, hostSample([reading('a', 'cpu_load', 2)], {}, 1950), 1800)
    expect(history.map(p => p.time)).toEqual([1950])           // 100 is older than 1950 - 1800
    expect(appendSample(history, hostSample([reading('a', 'cpu_load', 3)], {}, 1950), 1800)).toBe(history)
    expect(hostSeries(history, 'a')).toEqual([{ time: 1950, value: 2 }])
  })

  it('draws a line within the box, and nothing for one point', () => {
    expect(sparkPoints([{ time: 0, value: 1 }], 100, 20)).toBe('')
    const points = sparkPoints([{ time: 0, value: 0 }, { time: 10, value: 100 }], 100, 20, { min: 0, max: 100 })
    expect(points).toBe('0.0,18.0 100.0,2.0')
  })
})

describe('host bar', () => {
  useFreshApp()

  const snapshot = {
    interval: 5, history_seconds: 1800, thresholds: {}, time: 1000,
    readings: [reading('cpu.load', 'cpu_load', 10)], vms: {},
    history: [
      { time: 940, values: { 'cpu.load': 5 }, vms: {} },
      { time: 970, values: { 'cpu.load': 8 }, vms: {} },
      { time: 1000, values: { 'cpu.load': 10 }, vms: {} },
    ],
  }

  it('shows readings by device and memory per VM, highlights what is over its threshold', async () => {
    const { wrapper, es } = await openPage('/vms', { 'GET /host': ok(snapshot) })
    es.emit('host', hostSample([
      reading('cpu.load', 'cpu_load', 12), reading('cpu.temp', 'cpu_temp', 91),
      reading('memory', 'memory', 50), reading('nvme0n1.temp', 'nvme_temp', 72, { device: 'Samsung 980' }),
    ], { work: 12 * GIB, priv: 3 * GIB }))
    await flushPromises()
    const bar = wrapper.find('[data-testid="host-bar"]')
    const chips = Object.fromEntries(bar.findAll('[data-testid="host-chip"]').map(c => [c.attributes('data-id'), c.attributes('data-over')]))
    expect(chips).toEqual({ 'cpu.load': 'false', 'cpu.temp': 'true', memory: 'false', 'nvme0n1.temp': 'true' })
    expect(bar.attributes('data-over')).toBe('true')
    // one icon per device, both CPU values behind it
    const groups = bar.findAll('[data-testid="host-group"]')
    expect(groups.map(g => [g.attributes('data-device'), g.findAll('[data-testid="host-chip"]').length])).toEqual([['cpu', 2], ['memory', 1], ['nvme', 1]])
    const memory = bar.findAll('[data-testid="host-bar-memory-row"]').map(r => [r.attributes('data-vm'), r.attributes('data-bytes')])
    expect(memory).toEqual([['work', String(12 * GIB)], ['priv', String(3 * GIB)]])
    // not highlighted: a Host within its thresholds
    es.emit('host', hostSample([reading('cpu.load', 'cpu_load', 12), reading('cpu.temp', 'cpu_temp', 60)]))
    await flushPromises()
    expect(wrapper.find('[data-testid="host-bar"]').attributes('data-over')).toBe('false')
  })

  it('names every icon and every value: what it is, the device, the threshold it is over', async () => {
    const { wrapper, es } = await openPage('/vms', { 'GET /host': ok(snapshot) })
    es.emit('host', hostSample([
      reading('cpu.load', 'cpu_load', 12), reading('nvme0n1.temp', 'nvme_temp', 72, { device: 'Samsung 980' }),
      reading('swap', 'swap', 95),
    ], { work: 4 * GIB }))
    await flushPromises()
    const bar = wrapper.find('[data-testid="host-bar"]')
    expect(bar.find('[data-testid="host-bar-icon"]').attributes('aria-label')).toBe('Host: readings of this machine')
    expect(bar.findAll('[data-testid="host-device"]').map(d => d.attributes('aria-label'))).toEqual(['CPU', 'NVMe drive'])
    expect(bar.find('[data-testid="host-bar-memory-icon"]').attributes('aria-label')).toBe('Memory each VM uses now')
    const labels = Object.fromEntries(bar.findAll('[data-testid="host-chip"]').map(c => [c.attributes('data-id'), c.attributes('aria-label')]))
    expect(labels['cpu.load']).toBe('CPU load: 12 %')
    expect(labels['nvme0n1.temp']).toBe('NVMe temperature · Samsung 980 · Over 70 °C: 72 °C')
    // a device without an icon keeps its word
    expect(bar.find('[data-testid="host-chip"][data-id="swap"]').text()).toContain('Swap')
    // a tap opens the tooltip (no hover on a touch screen)
    await bar.find('[data-testid="host-device"]').trigger('click')
    await flushPromises()
    expect(document.body.querySelector('[role="tooltip"]')?.textContent).toContain('CPU')
  })

  it('leads to the tiles with the history on the System page, highlighting there too', async () => {
    const { wrapper, es } = await openPage('/vms', { 'GET /host': ok(snapshot) })
    es.emit('host', hostSample([reading('cpu.load', 'cpu_load', 12), reading('gpu0.temp', 'gpu_temp', 90, { device: 'TITAN RTX' })], { work: 4 * GIB }, 1030))
    await flushPromises()
    expect(wrapper.find('[data-testid="host-tile"]').exists()).toBe(false)
    const all = wrapper.find('[data-testid="host-bar-all"]')
    expect(all.attributes('aria-label')).toBe('All readings with their history')
    expect(all.attributes('href')).toBe('/system?tab=host')
    await useRouter().push('/system?tab=host')
    await flushPromises()
    const tiles = wrapper.findAll('[data-testid="system-host"] [data-testid="host-tile"]')
    expect(tiles.map(t => [t.attributes('data-id'), t.attributes('data-over')])).toEqual([['cpu.load', 'false'], ['gpu0.temp', 'true']])
    expect(tiles[1]!.text()).toContain('TITAN RTX')
    expect(tiles[1]!.text()).toContain('90 °C')
    expect(tiles[1]!.text()).toContain('Over 87 °C')
    // 3 fetched points + the live one: a line
    expect(tiles[0]!.find('polyline').attributes('points')!.split(' ')).toHaveLength(4)
    expect(wrapper.find('[data-testid="host-vm-row"]').text()).toContain('work')
  })

  it('shows a failed read of the history in the tiles, with Retry, and the live readings', async () => {
    let fail = true
    const { wrapper, es } = await openPage('/system', {
      'GET /host': () => (fail ? { status: 500, body: { error: { code: 'internal', message: 'x' } } } : ok(snapshot)),
    })
    es.emit('host', hostSample([reading('cpu.load', 'cpu_load', 12)], {}, 1030))
    await flushPromises()
    // the live sample is the first copy: the history could not be added to it
    const failure = wrapper.find('[data-testid="system-host"] [data-testid="host-error"]')
    expect(failure.attributes('data-read')).toBe('stale')
    expect(wrapper.findAll('[data-testid="host-chip"]')).toHaveLength(1)
    fail = false
    await failure.findAll('button').find(b => b.text() === 'Retry')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="host-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="host-tile"] polyline').attributes('points')!.split(' ')).toHaveLength(3)
  })

  it('reads the history again after a reconnect that could not resume, with the gap filled', async () => {
    let answer = snapshot
    const { wrapper, api, es } = await openPage('/system', { 'GET /host': () => ok(answer) })
    const points = () => wrapper.find('[data-testid="host-tile"] polyline').attributes('points')!.split(' ')
    expect(points()).toHaveLength(3)
    answer = { ...snapshot, history: [...snapshot.history, ...[1005, 1010, 1015].map(time => ({ time, values: { 'cpu.load': 11 }, vms: {} }))] }
    es.emit('hello', { stream: 'efgh5678', resumed: false })
    await flushPromises()
    expect(api.calls.filter(c => c.path === '/host')).toHaveLength(2)
    expect(points()).toHaveLength(6)
  })

  it('says so when the Host has no readings', async () => {
    const { wrapper } = await openPage('/vms', { 'GET /host': { status: 503, body: { error: { code: 'readings_unavailable', message: 'x' } } } })
    expect(wrapper.find('[data-testid="host-bar-empty"]').text()).toContain('not available')
  })
})
