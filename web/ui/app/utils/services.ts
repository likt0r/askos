/** How many of the Host's units failed (the `services` list: `state` is the backend's word for the unit). */
export function failedUnits(services: unknown): number {
  return Array.isArray(services) ? services.filter(u => (u as { state?: string } | null)?.state === 'failed').length : 0
}
