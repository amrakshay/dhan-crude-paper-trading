import { useCallback, useEffect, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import {
  Alert,
  Box,
  Chip,
  CircularProgress,
  Grid,
  Paper,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tabs,
  Tooltip,
  Typography,
} from '@mui/material';
import { useTheme } from '@mui/material/styles';
import { mirrorApi } from '../api/mirror';
import { chipTone } from '../theme/chipTone';
import { useActivePortfolio } from '../portfolios/ActivePortfolioContext';
import { formatIstDateTime, formatPrice, formatQty } from '../utils/format';

/**
 * Zen Credit Spread (Dhan mirror).
 *
 * Every real NIFTY option fill in the Dhan account -- which is Zen's, since
 * nothing else trades NIFTY options there -- beside the paper copy made at
 * the same moment. The page's job is the GAP: his price against paper's, and
 * how long paper took. Paper earns its own price on this application's book;
 * it never copies his.
 *
 * Honesty rules as on the other strategy pages: an unmeasured figure is a
 * dash, never 0, and the page says in words when it is not armed.
 */
const TABS = [
  { key: 'fills', label: 'Fills' },
  { key: 'positions', label: 'Positions' },
  { key: 'stream', label: 'Stream' },
];

const TONES = {
  COPIED: 'done', SAFETY_CLOSE: 'done', EXPIRED: 'done',
  PARTIAL: 'pending', NOT_ARMED: 'neutral', IGNORED: 'neutral', NOTHING_HELD: 'neutral',
  NO_PORTFOLIO: 'problem', REFUSED: 'problem', MISSED: 'problem', PENDING: 'pending',
  CONNECTED: 'done', CONNECTING: 'pending', RECONNECTING: 'problem', AUTH_REFUSED: 'problem',
  IDLE: 'neutral', STOPPED: 'neutral',
};

const OUTCOME_HELP = {
  COPIED: 'Paper filled the whole leg.',
  PARTIAL: 'Paper filled part of it (thin book, or it held less to sell).',
  REFUSED: 'The paper order was refused: funds, limits, or no book to fill against.',
  MISSED: 'An entry seen only in the trade book after a gap in the stream; not copied late.',
  NOT_ARMED: 'Journalled only: the strategy is enabled but not armed.',
  NO_PORTFOLIO: 'Armed, but no portfolio runs this strategy.',
  NOTHING_HELD: 'His exit, and paper held nothing to sell.',
  IGNORED: 'Not copyable: uneven lots or a product other than Intraday / Carry-forward.',
  SAFETY_CLOSE: 'Paper held more than he does, so the difference was closed.',
  EXPIRED: 'His contract expired with no trade: settled at intrinsic value from the official close.',
};

const money = (value) => (value === null || value === undefined ? '—' : `₹${formatPrice(value)}`);

function ToneChip({ label, tone, help }) {
  const theme = useTheme();
  const chip = (
    <Chip size="small" variant="outlined" label={label.replace(/_/g, ' ')}
      sx={chipTone(theme, tone || TONES[label] || 'neutral')} />
  );
  return help ? <Tooltip title={help}><span>{chip}</span></Tooltip> : chip;
}

function Metric({ label, value, hint }) {
  return (
    <Paper variant="outlined" sx={{ p: 1.5, height: '100%' }}>
      <Typography variant="caption" color="text.secondary">{label}</Typography>
      <Typography variant="h6">{value}</Typography>
      {hint ? <Typography variant="caption" color="text.secondary">{hint}</Typography> : null}
    </Paper>
  );
}

export default function ZenMirrorPage() {
  const { activeId } = useActivePortfolio();
  const [searchParams, setSearchParams] = useSearchParams();
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);

  const requested = searchParams.get('tab') || 'fills';
  const tab = TABS.some((one) => one.key === requested) ? requested : 'fills';

  const load = useCallback(async () => {
    try {
      setData(await mirrorApi.overview(activeId));
      setError(null);
    } catch (err) {
      setError(err?.message || 'Could not load the Zen mirror.');
    }
  }, [activeId]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 5000);
    return () => clearInterval(timer);
  }, [load]);

  if (!data && !error) {
    return <Box sx={{ p: 4, textAlign: 'center' }}><CircularProgress /></Box>;
  }

  const summary = data?.summary || {};
  const stream = data?.stream || {};
  const paper = data?.paper || {};

  return (
    <Box sx={{ p: { xs: 1, sm: 2 } }}>
      <Stack direction={{ xs: 'column', sm: 'row' }} justifyContent="space-between"
        alignItems={{ sm: 'center' }} spacing={1} sx={{ mb: 2 }}>
        <Box>
          <Typography variant="h5">{data?.label || 'Zen Credit Spread (mirror)'}</Typography>
          <Typography variant="body2" color="text.secondary">
            Your real NIFTY option fills from Dhan, copied into paper at the same moment and
            the same lots. Paper fills on its own book; the gap is the measurement.
          </Typography>
        </Box>
        <Stack direction="row" spacing={1}>
          <ToneChip label={data?.enabled ? 'ENABLED' : 'OFF'} tone={data?.enabled ? 'done' : 'neutral'}
            help="Enabled connects to Dhan's order stream and journals every fill. Switched on the Strategies page." />
          <ToneChip label={data?.armed ? 'ARMED' : 'NOT ARMED'} tone={data?.armed ? 'done' : 'neutral'}
            help="Armed also places the paper copies. Unarmed, every fill is journalled and nothing is placed." />
          <ToneChip label={stream.state || 'IDLE'} help={stream.detail || 'Dhan order-update stream'} />
        </Stack>
      </Stack>

      {error ? <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert> : null}

      {data && data.portfolios.length === 0 ? (
        <Alert severity="info" sx={{ mb: 2 }}>
          No portfolio runs this strategy yet, so nothing can be copied. Create one (₹2,00,000)
          on the Portfolios page and attach Zen Credit Spread to it.
        </Alert>
      ) : null}

      {data && data.enabled && !data.armed ? (
        <Alert severity="info" sx={{ mb: 2 }}>
          Not armed: every real fill is journalled with what would have been done, and no
          paper order is placed. Arm it on the Strategies page once a real fill has shown up
          here correctly.
        </Alert>
      ) : null}

      <Grid container spacing={1.5} sx={{ mb: 2 }}>
        <Grid item xs={6} md={2}>
          <Metric label="Real fills" value={formatQty(summary.realFills ?? null)}
            hint={`${summary.entries ?? 0} entries · ${summary.exits ?? 0} exits`} />
        </Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Copy rate" value={summary.copyRate === null || summary.copyRate === undefined ? '—' : `${summary.copyRate}%`}
            hint="Copied or partly copied" />
        </Grid>
        <Grid item xs={6} md={2}>
          <Metric label="His realised (gross)" value={money(summary.hisRealizedGross)}
            hint="From his fills; charges not known here" />
        </Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Paper realised (gross)" value={money(paper.realizedGross)}
            hint={`Charges ${money(paper.charges)}`} />
        </Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Slippage vs his price" value={money(summary.slippageRupees)}
            hint={`${summary.slippageFills ?? 0} fills · positive = paper worse`} />
        </Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Average delay"
            value={summary.averageDelaySeconds === null || summary.averageDelaySeconds === undefined ? '—' : `${summary.averageDelaySeconds} s`}
            hint={summary.maxDelaySeconds === null || summary.maxDelaySeconds === undefined ? 'His fill to paper fill' : `Worst ${summary.maxDelaySeconds} s`} />
        </Grid>
      </Grid>

      <Tabs value={tab} onChange={(_e, value) => setSearchParams({ tab: value })}
        variant="scrollable" sx={{ mb: 2, borderBottom: 1, borderColor: 'divider' }}>
        {TABS.map((one) => <Tab key={one.key} value={one.key} label={one.label} />)}
      </Tabs>

      {data && tab === 'fills' ? <FillsTab fills={data.fills} /> : null}
      {data && tab === 'positions' ? <PositionsTab his={data.hisPositions} paper={paper.open} /> : null}
      {data && tab === 'stream' ? <StreamTab stream={stream} notes={data.notes} /> : null}
    </Box>
  );
}

function FillsTab({ fills }) {
  if (!fills.length) {
    return (
      <Typography color="text.secondary" sx={{ p: 2 }}>
        No real NIFTY option fill has been seen yet. Fills appear here the moment Dhan reports
        them, whether the strategy is armed or not.
      </Typography>
    );
  }
  return (
    <TableContainer component={Paper} variant="outlined">
      <Table size="small">
        <TableHead>
          <TableRow>
            <TableCell>His fill</TableCell>
            <TableCell>Contract</TableCell>
            <TableCell>Side</TableCell>
            <TableCell align="right">Qty</TableCell>
            <TableCell align="right">His price</TableCell>
            <TableCell align="right">Paper price</TableCell>
            <TableCell align="right">Slippage</TableCell>
            <TableCell align="right">Delay</TableCell>
            <TableCell align="right">His P&amp;L</TableCell>
            <TableCell>Outcome</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {fills.map((fill) => (
            <TableRow key={fill.id} hover>
              <TableCell sx={{ whiteSpace: 'nowrap' }}>
                {formatIstDateTime(fill.hisTime || fill.receivedAt)}
                {fill.source !== 'STREAM' ? (
                  <Typography variant="caption" color="text.secondary" display="block">
                    {{ TRADE_BOOK: 'from trade history', TRADE_POLL: 'from trade-book poll', EXPIRY: 'expiry settlement' }[fill.source] || 'safety'}
                  </Typography>
                ) : null}
              </TableCell>
              <TableCell>
                {fill.tradingSymbol}
                <Typography variant="caption" color="text.secondary" display="block">
                  {fill.product ? fill.product.toLowerCase() : ''}
                </Typography>
              </TableCell>
              <TableCell>{fill.side} · {fill.leg.toLowerCase()}</TableCell>
              <TableCell align="right">
                {formatQty(fill.quantity)}
                {fill.paperQuantity !== null && fill.paperQuantity !== fill.quantity ? (
                  <Typography variant="caption" color="text.secondary" display="block">
                    paper {formatQty(fill.paperQuantity)}
                  </Typography>
                ) : null}
              </TableCell>
              <TableCell align="right">{fill.hisPrice ? formatPrice(fill.hisPrice) : '—'}</TableCell>
              <TableCell align="right">{fill.paperPrice ? formatPrice(fill.paperPrice) : '—'}</TableCell>
              <TableCell align="right">
                {fill.slippage ? (
                  <Tooltip title={`${fill.slippage.perUnit} per unit${fill.slippage.percent ? ` · ${fill.slippage.percent}%` : ''}`}>
                    <span>{money(fill.slippage.rupees)}</span>
                  </Tooltip>
                ) : '—'}
              </TableCell>
              <TableCell align="right">{fill.delaySeconds === null ? '—' : `${fill.delaySeconds} s`}</TableCell>
              <TableCell align="right">{fill.hisRealizedPnl ? money(fill.hisRealizedPnl) : '—'}</TableCell>
              <TableCell>
                <ToneChip label={fill.outcome} help={fill.reason || OUTCOME_HELP[fill.outcome]} />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

function PositionsTab({ his, paper }) {
  const rows = (items, emptyText) => (items.length ? items.map((one) => (
    <TableRow key={`${one.securityId}-${one.product || ''}`}>
      <TableCell>{one.tradingSymbol || one.securityId}</TableCell>
      <TableCell align="right">{formatQty(one.netQuantity)}</TableCell>
      <TableCell align="right">{one.averagePrice ? formatPrice(one.averagePrice) : '—'}</TableCell>
      <TableCell>{one.product ? one.product.toLowerCase() : ''}</TableCell>
    </TableRow>
  )) : (
    <TableRow><TableCell colSpan={4}><Typography color="text.secondary">{emptyText}</Typography></TableCell></TableRow>
  ));
  const table = (title, items, emptyText, note) => (
    <Grid item xs={12} md={6}>
      <Typography variant="subtitle2" sx={{ mb: 1 }}>{title}</Typography>
      <TableContainer component={Paper} variant="outlined">
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Contract</TableCell>
              <TableCell align="right">Net qty</TableCell>
              <TableCell align="right">Average</TableCell>
              <TableCell>Product</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>{rows(items, emptyText)}</TableBody>
        </Table>
      </TableContainer>
      {note ? <Typography variant="caption" color="text.secondary">{note}</Typography> : null}
    </Grid>
  );
  return (
    <Grid container spacing={2}>
      {table('His (real, as watched)', his, 'Flat.',
        'Built from the fills seen since the mirror was switched on; positions held before then are not known.')}
      {table('Paper', paper, 'Flat.', null)}
    </Grid>
  );
}

function StreamTab({ stream, notes }) {
  const line = (label, value) => (
    <TableRow>
      <TableCell sx={{ width: 220 }}>{label}</TableCell>
      <TableCell>{value ?? '—'}</TableCell>
    </TableRow>
  );
  return (
    <Stack spacing={2}>
      <TableContainer component={Paper} variant="outlined">
        <Table size="small">
          <TableBody>
            {line('State', <ToneChip label={stream.state || 'IDLE'} />)}
            {line('Detail', stream.detail)}
            {line('Connected since', stream.connectedSince ? formatIstDateTime(stream.connectedSince) : null)}
            {line('Last message', stream.lastMessageAt ? formatIstDateTime(stream.lastMessageAt) : null)}
            {line('Messages', formatQty(stream.messages ?? null))}
            {line('Orders handled', formatQty(stream.fillsHandled ?? null))}
            {line('Reconnects', formatQty(stream.reconnects ?? null))}
            {line('Trade-book polls', formatQty(stream.polls ?? null))}
            {line('Last poll', stream.lastPollAt ? formatIstDateTime(stream.lastPollAt) : null)}
            {line('Poll error', stream.lastPollError)}
            {line('Last catch-up', stream.lastReconcileAt ? `${formatIstDateTime(stream.lastReconcileAt)} — ${stream.lastReconcile}` : null)}
            {line('Last error', stream.lastError)}
          </TableBody>
        </Table>
      </TableContainer>
      <Typography variant="caption" color="text.secondary">{stream.note}</Typography>
      {(notes || []).map((note) => (
        <Alert key={note} severity="info" variant="outlined">{note}</Alert>
      ))}
    </Stack>
  );
}
