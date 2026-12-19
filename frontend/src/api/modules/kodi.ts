import type { components } from '../generated/schema'
import { openApiClient, openApiData } from '../transport'

export type KodiDevice = components['schemas']['KodiDeviceResponse']

export type KodiHidden = components['schemas']['KodiHiddenResponse']

export const kodiApi = {
  devices: () => openApiData(openApiClient.GET('/api/v1/kodi/devices')),
  pairingCode: () => openApiData(openApiClient.POST('/api/v1/kodi/pairing-code')),
  disconnect: (id: string) => openApiData(openApiClient.DELETE('/api/v1/kodi/devices/{device_id}', { params: { path: { device_id: id } } })),
  hidden: () => openApiData(openApiClient.GET('/api/v1/kodi/hidden')),
  setVisibility: (mediaType: 'movies' | 'shows', ids: string[], hidden: boolean) =>
    openApiData(openApiClient.PUT('/api/v1/kodi/visibility', { body: { media_type: mediaType, ids, hidden } })),
}
