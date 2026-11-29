import { api } from './client';

/**
 * Zen Credit Spread (Dhan mirror): the stream's state, totals, his and paper's
 * open positions, and every real fill beside its paper copy -- one read-only
 * payload. Unmeasured figures arrive as `null`, never 0.
 */
export const mirrorApi = {
  overview: (portfolioId) =>
    api.get(`/mirror/overview${portfolioId ? `?portfolioId=${portfolioId}` : ''}`),
};
