import { api } from './client';

/**
 * BTST Options (Sanket): today's two legs, what is held overnight, the
 * journal and performance -- read-only. `health` is admin-only and the server
 * refuses it to anyone else regardless of this client. Unmeasured figures
 * arrive as `null`, never 0.
 */
export const btstOptionsApi = {
  overview: (portfolioId) =>
    api.get(`/btst-options/overview${portfolioId ? `?portfolioId=${portfolioId}` : ''}`),
  candidates: (sessionId) => api.get(`/btst-options/marks/${sessionId}/candidates`),
  legEvents: (legId) => api.get(`/btst-options/legs/${legId}/events`),
  health: () => api.get('/btst-options/health'),
};
