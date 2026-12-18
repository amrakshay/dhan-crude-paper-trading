import { useCallback, useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Collapse,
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
import { btstOptionsApi } from '../api/btstOptions';
import { connectionsApi } from '../api/connections';
import AlertsPanel from '../components/AlertsPanel';
import { useAuth } from '../auth/AuthContext';
import { useActivePortfolio } from '../portfolios/ActivePortfolioContext';
import { chipTone } from '../theme/chipTone';
import { formatIstDateTime, formatPrice, formatQty } from '../utils/format';

/**
 * BTST Options (Sanket).
 *
 * At 09:20 it marks, on each side, the NIFTY weekly option nearest Rs 62.5
 * within Rs 50-75; buys it if it trades 1.5x that price later the same day;
 * stops at half the fill; otherwise sells at 09:25 the next trading day.
 *
 * Every number about the rules comes from the payload (the strategy's YAML),
 * never from this file. Unmeasured is a dash, never 0. The page polls at 10 s
 * and opens no socket: it is a record, and the leg watcher -- not this page --
 * is what watches prices.
 */
const STRATEGY = 'nse-btst-options';

const TABS = [
  { key: 'today', label: 'Today' },
  { key: 'journal', label: 'Journal' },
  { key: 'performance', label: 'Performance' },
  { key: 'how-it-works', label: 'How it works' },
  { key: 'health', label: 'Health', adminOnly: true },
  { key: 'alerts', label: 'Alerts', adminOnly: true },
];

const TONES = {
  ARMED: 'pending', FILLING: 'pending', FILLED: 'pending',
  EXITED: 'done', STOPPED: 'done',
  EXITED_LATE: 'problem', FAILED: 'problem', MARK_FAILED: 'problem',
  NOT_TRIGGERED: 'neutral', NOT_ENTERED: 'neutral', NOT_HELD: 'neutral',
  NO_STRIKE: 'neutral', NO_CAPITAL: 'neutral', NO_SESSION: 'neutral',
  COMPLETED: 'done', SKIPPED: 'neutral', RUNNING: 'pending',
};

const dash = '—';
const money = (value) => (value === null || value === undefined ? dash : `₹${formatPrice(value)}`);
const price = (value) => (value === null || value === undefined ? dash : formatPrice(value));

function ToneChip({ label, tone, help }) {
  const theme = useTheme();
  const chip = (
    <Chip size="small" variant="outlined" label={String(label).replace(/_/g, ' ')}
      sx={chipTone(theme, tone || TONES[label] || 'neutral')} />
  );
  return help ? <Tooltip title={help}><span>{chip}</span></Tooltip> : chip;
}

function Metric({ label, value, hint }) {
  return (
    <Paper variant="outlined" sx={{ p: 1.5, height: '100%' }}>
      <Typography variant="caption" color="text.secondary">{label}</Typography>
      <Typography variant="h6" className="numeric">{value}</Typography>
      {hint ? <Typography variant="caption" color="text.secondary">{hint}</Typography> : null}
    </Paper>
  );
}

export default function BtstOptionsPage() {
  const { isAdmin } = useAuth();
  const { activeId } = useActivePortfolio();
  const [searchParams, setSearchParams] = useSearchParams();
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [health, setHealth] = useState(null);
  const [healthError, setHealthError] = useState(null);
  const [catalogue, setCatalogue] = useState(null);
  const [catalogueError, setCatalogueError] = useState(null);

  const tabs = useMemo(() => TABS.filter((one) => !one.adminOnly || isAdmin), [isAdmin]);
  const requested = searchParams.get('tab') || 'today';
  const tab = tabs.some((one) => one.key === requested) ? requested : 'today';

  const load = useCallback(async () => {
    try {
      setData(await btstOptionsApi.overview(activeId));
      setError(null);
    } catch (err) {
      setError(err?.message || 'Could not load BTST Options.');
    }
    // Admin-only reads ride the same poll; their failures stay off `error`
    // so a hiccup there cannot blank the tabs beside them.
    if (!isAdmin) return;
    try {
      setHealth(await btstOptionsApi.health());
      setHealthError(null);
    } catch (err) {
      setHealthError(err?.message || 'Could not load health.');
    }
    try {
      setCatalogue(await connectionsApi.catalogue(STRATEGY));
      setCatalogueError(null);
    } catch (err) {
      setCatalogueError(err?.message || 'Could not load the alert catalogue.');
    }
  }, [activeId, isAdmin]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 10000);
    return () => clearInterval(timer);
  }, [load]);

  if (!data && !error) {
    return <Box sx={{ p: 4, textAlign: 'center' }}><CircularProgress /></Box>;
  }

  const rules = data?.rules || {};
  const moneyRow = data?.money;

  return (
    <Box sx={{ p: { xs: 1, sm: 2 } }}>
      <Stack direction={{ xs: 'column', sm: 'row' }} justifyContent="space-between"
        alignItems={{ sm: 'center' }} spacing={1} sx={{ mb: 2 }}>
        <Box>
          <Typography variant="h5">{data?.label || 'BTST Options (Sanket)'}</Typography>
          <Typography variant="body2" color="text.secondary">
            {rules.underlying} weekly options: marked at {rules.markAt}, bought at {rules.triggerMultiple}× the
            mark the same day, stopped at {rules.stopFraction}× the fill, otherwise sold at {rules.exitAt} the
            next trading day.
          </Typography>
        </Box>
        <Stack direction="row" spacing={1}>
          <ToneChip label={data?.enabled ? 'ENABLED' : 'OFF'} tone={data?.enabled ? 'done' : 'neutral'}
            help="Enabled marks every morning and journals. Switched on the Strategies page." />
          <ToneChip label={data?.armed ? 'ARMED' : 'NOT ARMED'} tone={data?.armed ? 'done' : 'neutral'}
            help="Armed also places the paper orders. Unarmed, a trigger is journalled and nothing is bought." />
        </Stack>
      </Stack>

      {error ? <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert> : null}
      {data && data.portfolios.length === 0 ? (
        <Alert severity="info" sx={{ mb: 2 }}>
          No portfolio runs this strategy yet, so nothing can be marked or traded. Create
          &quot;BTST Options (Sanket)&quot; with ₹3,00,000 (scripts/create_btst_options_portfolio.py).
        </Alert>
      ) : null}
      {data && data.enabled && !data.armed ? (
        <Alert severity="info" sx={{ mb: 2 }}>
          Not armed: every morning is marked and every trigger is journalled with what would have been
          bought, and no paper order is placed. Held legs are not sold while unarmed either.
        </Alert>
      ) : null}

      {moneyRow ? (
        <Grid container spacing={1.5} sx={{ mb: 2 }}>
          <Grid item xs={6} md={3}><Metric label="Cash" value={money(moneyRow.cash)} /></Grid>
          <Grid item xs={6} md={3}>
            <Metric label="Blocked margin" value={money(moneyRow.blockedMargin)} hint="estimate" />
          </Grid>
          <Grid item xs={6} md={3}><Metric label="Available" value={money(moneyRow.available)} /></Grid>
          <Grid item xs={6} md={3}>
            <Metric label="Equity" value={moneyRow.equity === null ? 'no mark' : money(moneyRow.equity)}
              hint={moneyRow.equityWithheldBecause || `Sizes the next mark: ₹${formatPrice(rules.capitalPerLot)} a lot, at most ${rules.maxLots}`} />
          </Grid>
        </Grid>
      ) : null}

      <Tabs value={tab} onChange={(_e, value) => setSearchParams({ tab: value })}
        variant="scrollable" sx={{ mb: 2, borderBottom: 1, borderColor: 'divider' }}>
        {tabs.map((one) => <Tab key={one.key} value={one.key} label={one.label} />)}
      </Tabs>

      {data && tab === 'today' ? <TodayTab data={data} /> : null}
      {data && tab === 'journal' ? <JournalTab journal={data.journal} /> : null}
      {data && tab === 'performance' ? <PerformanceTab performance={data.performance} backtest={data.backtest} /> : null}
      {data && tab === 'how-it-works' ? <RulesTab rules={rules} /> : null}
      {tab === 'health' && isAdmin ? <HealthTab health={health} error={healthError} /> : null}
      {tab === 'alerts' && isAdmin ? (
        <AlertsPanel catalogue={catalogue} error={catalogueError} loading={!catalogue && !catalogueError}
          strategyKey={STRATEGY} />
      ) : null}
    </Box>
  );
}

function LegTable({ legs, empty, showDay }) {
  if (!legs.length) {
    return <Typography color="text.secondary" sx={{ p: 2 }}>{empty}</Typography>;
  }
  return (
    <TableContainer component={Paper} variant="outlined">
      <Table size="small">
        <TableHead>
          <TableRow>
            {showDay ? <TableCell>Marked</TableCell> : null}
            <TableCell>Side</TableCell>
            <TableCell>Contract</TableCell>
            <TableCell align="right">09:20</TableCell>
            <TableCell align="right">Trigger</TableCell>
            <TableCell align="right">LTP</TableCell>
            <TableCell align="right">Distance</TableCell>
            <TableCell align="right">Fill</TableCell>
            <TableCell align="right">Stop</TableCell>
            <TableCell align="right">Exit</TableCell>
            <TableCell align="right">P&amp;L</TableCell>
            <TableCell>State</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {legs.map((leg) => (
            <TableRow key={leg.id} hover>
              {showDay ? <TableCell>{leg.sessionDate}</TableCell> : null}
              <TableCell>{leg.side}</TableCell>
              <TableCell>
                {leg.contract || (leg.strike ? `${leg.strike} ${leg.side}` : dash)}
                {leg.lots ? (
                  <Typography variant="caption" color="text.secondary" display="block">
                    {leg.lots} lot(s){leg.quantity ? ` · ${formatQty(leg.quantity)} held` : ''}
                  </Typography>
                ) : null}
              </TableCell>
              <TableCell align="right" className="numeric">{price(leg.mark)}</TableCell>
              <TableCell align="right" className="numeric">{price(leg.trigger)}</TableCell>
              <TableCell align="right" className="numeric">{price(leg.ltp)}</TableCell>
              <TableCell align="right" className="numeric">
                {leg.distancePercent === null ? dash : `${leg.distancePercent}% to ${leg.distanceTo}`}
              </TableCell>
              <TableCell align="right" className="numeric">
                {price(leg.entry)}
                {leg.fillVsTrigger !== null ? (
                  <Typography variant="caption" color="text.secondary" display="block">
                    {leg.fillVsTrigger} vs trigger
                  </Typography>
                ) : null}
              </TableCell>
              <TableCell align="right" className="numeric">{price(leg.stop)}</TableCell>
              <TableCell align="right" className="numeric">
                {price(leg.exit)}
                {leg.exitDelayMinutes ? (
                  <Typography variant="caption" color="error" display="block">{leg.exitDelayMinutes} min late</Typography>
                ) : leg.exitDue && !leg.exit ? (
                  <Typography variant="caption" color="text.secondary" display="block">due {leg.exitDue}</Typography>
                ) : null}
              </TableCell>
              <TableCell align="right" className="numeric">
                {leg.netPnl !== null ? money(leg.netPnl)
                  : leg.grossPnl !== null ? `${money(leg.grossPnl)} gross`
                    : leg.unrealisedPnl !== null ? `${money(leg.unrealisedPnl)} open` : dash}
              </TableCell>
              <TableCell>
                <ToneChip label={leg.state} help={leg.reason || leg.stateHelp} />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

function TodayTab({ data }) {
  return (
    <Stack spacing={2}>
      <Box>
        <Typography variant="subtitle2" sx={{ mb: 1 }}>Today, {data.today}</Typography>
        <LegTable legs={data.todayLegs}
          empty={`Nothing marked yet today. The mark is at ${data.rules.markAt} on a trading day, while the strategy is enabled.`} />
      </Box>
      <Box>
        <Typography variant="subtitle2" sx={{ mb: 1 }}>Held overnight</Typography>
        <LegTable legs={data.heldLegs} showDay empty="Nothing is held." />
      </Box>
      <Typography variant="caption" color="text.secondary">
        LTP is the server&apos;s book at the last poll (10 s). Hover a state for its reason. A fill above the trigger is
        the price of a MARKET order at the far side of the book: there is no stop order type, so the trigger is
        watched and a market order sent when it trades.
      </Typography>
    </Stack>
  );
}

function JournalTab({ journal }) {
  const [open, setOpen] = useState(null);
  const [candidates, setCandidates] = useState({});
  const show = async (sessionId) => {
    setOpen(open === sessionId ? null : sessionId);
    if (!candidates[sessionId]) {
      try {
        const body = await btstOptionsApi.candidates(sessionId);
        setCandidates((prev) => ({ ...prev, [sessionId]: body.candidates }));
      } catch (err) {
        setCandidates((prev) => ({ ...prev, [sessionId]: [] }));
      }
    }
  };
  if (!journal.length) {
    return <Typography color="text.secondary" sx={{ p: 2 }}>Nothing has been marked yet.</Typography>;
  }
  return (
    <Stack spacing={2}>
      {journal.map((day) => (
        <Paper key={day.date} variant="outlined" sx={{ p: 1.5 }}>
          <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" sx={{ mb: 1 }}>
            <Typography variant="subtitle2">{day.date}</Typography>
            {day.runs.map((run) => (
              <Tooltip key={run.id} title={run.message || ''}>
                <span><ToneChip label={`${run.kind} ${run.status}`} tone={TONES[run.status]} /></span>
              </Tooltip>
            ))}
            {day.runs.filter((run) => run.kind === 'MARK' && run.status === 'COMPLETED').map((run) => (
              <Button key={`c${run.id}`} size="small" onClick={() => show(run.id)}>
                {open === run.id ? 'Hide' : 'Show'} the strikes priced
              </Button>
            ))}
          </Stack>
          {day.runs.filter((run) => run.kind === 'MARK').map((run) => (
            <Typography key={`m${run.id}`} variant="caption" color="text.secondary" display="block">
              {run.message}{run.spot ? ` · NIFTY ${formatPrice(run.spot)}` : ''}
            </Typography>
          ))}
          {day.runs.filter((run) => run.kind === 'MARK').map((run) => (
            <Collapse key={`k${run.id}`} in={open === run.id}>
              <CandidateTable rows={candidates[run.id] || []} />
            </Collapse>
          ))}
          <Box sx={{ mt: 1 }}><LegTable legs={day.legs} empty="No legs." /></Box>
        </Paper>
      ))}
    </Stack>
  );
}

function CandidateTable({ rows }) {
  if (!rows.length) return <Typography variant="caption" color="text.secondary">No candidates recorded.</Typography>;
  return (
    <Table size="small" sx={{ my: 1 }}>
      <TableHead>
        <TableRow><TableCell>Side</TableCell><TableCell align="right">Strike</TableCell>
          <TableCell align="right">09:20 price</TableCell><TableCell>In range</TableCell><TableCell>Chosen</TableCell></TableRow>
      </TableHead>
      <TableBody>
        {rows.filter((row) => row.inRange || row.chosen).map((row) => (
          <TableRow key={`${row.side}${row.strike}`} selected={row.chosen}>
            <TableCell>{row.side}</TableCell>
            <TableCell align="right" className="numeric">{price(row.strike)}</TableCell>
            <TableCell align="right" className="numeric">{price(row.price)}</TableCell>
            <TableCell>{row.inRange ? 'yes' : 'no'}</TableCell>
            <TableCell>{row.chosen ? 'chosen' : ''}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function EquityCurve({ curve }) {
  const theme = useTheme();
  if (curve.length < 2) return null;
  const values = curve.map((point) => Number(point.cumulative));
  const lo = Math.min(0, ...values);
  const hi = Math.max(0, ...values);
  const span = hi - lo || 1;
  const width = 600;
  const height = 160;
  const x = (i) => (i / (values.length - 1)) * width;
  const y = (v) => height - ((v - lo) / span) * height;
  const path = values.map((v, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  return (
    <Paper variant="outlined" sx={{ p: 1.5 }}>
      <Typography variant="caption" color="text.secondary">Cumulative P&amp;L, closed legs (net where charges are known)</Typography>
      <svg viewBox={`0 0 ${width} ${height}`} width="100%" height={height} role="img"
        aria-label="Cumulative P&L of closed legs">
        <line x1="0" x2={width} y1={y(0)} y2={y(0)} stroke={theme.palette.divider} strokeWidth="1" />
        <path d={path} fill="none" stroke={theme.palette.primary.main} strokeWidth="2" />
      </svg>
    </Paper>
  );
}

function PerformanceTab({ performance, backtest }) {
  return (
    <Stack spacing={2}>
      <Alert severity="warning" variant="outlined">{backtest.note}</Alert>
      <Grid container spacing={1.5}>
        <Grid item xs={6} md={2}><Metric label="Closed legs" value={formatQty(performance.trades)} /></Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Win rate" value={performance.winRate ? `${performance.winRate}%` : dash} />
        </Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Net P&L" value={money(performance.net)}
            hint={performance.netIsPartial ? 'some legs have no charges recorded' : `gross ${money(performance.gross)}`} />
        </Grid>
        <Grid item xs={6} md={2}><Metric label="Stopped" value={performance.stops ?? dash} /></Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Sold late" value={performance.late ?? dash} hint="after 09:25" />
        </Grid>
        <Grid item xs={6} md={2}>
          <Metric label="Fill vs trigger" value={performance.averageFillVsTrigger ?? dash}
            hint="Average ₹ per unit above the trigger. The backtest assumed 0." />
        </Grid>
      </Grid>
      {performance.trades ? <EquityCurve curve={performance.curve} /> : (
        <Typography color="text.secondary">{performance.note}</Typography>
      )}
      {performance.byMonth?.length ? (
        <TableContainer component={Paper} variant="outlined">
          <Table size="small">
            <TableHead><TableRow><TableCell>Month</TableCell><TableCell align="right">Legs</TableCell>
              <TableCell align="right">P&amp;L</TableCell></TableRow></TableHead>
            <TableBody>
              {performance.byMonth.map((row) => (
                <TableRow key={row.month}>
                  <TableCell>{row.month}</TableCell>
                  <TableCell align="right">{row.trades}</TableCell>
                  <TableCell align="right" className="numeric">{money(row.net)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      ) : null}
      <Typography variant="subtitle2">The backtest, for comparison (1 lot, pessimistic fills)</Typography>
      <Table size="small">
        <TableBody>
          {['dev', 'holdout'].map((key) => (
            <TableRow key={key}>
              <TableCell>{key === 'dev' ? 'Development' : 'Holdout'} ({backtest[key].period})</TableCell>
              <TableCell align="right" className="numeric">{money(backtest[key].net)}</TableCell>
              <TableCell align="right">t {backtest[key].t}</TableCell>
              <TableCell>
                <ToneChip label={backtest[key].verdict} tone={backtest[key].verdict === 'passed' ? 'done' : 'problem'} />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Stack>
  );
}

function RulesTab({ rules }) {
  const rows = [
    ['R1', `${rules.underlying}, the nearest weekly expiry, a call and a put, BUY only.`,
      rules.expiryDay === 'next_weekly' ? 'On the expiry day itself, next week\'s contract.' : rules.expiryDay],
    ['R2', `At ${rules.markAt}, on each side, mark the option nearest ₹${rules.premiumTarget} within ₹${rules.premiumMin}–${rules.premiumMax}.`,
      'Nothing in the range: no trade on that side today. A tie goes to the strike nearer NIFTY.'],
    ['R3', `Buy if it trades at ${rules.triggerMultiple}× the mark, any time until ${rules.triggerUntil}.`,
      'Watched every 500 ms; a MARKET order is sent when the last price reaches it, so the fill is the far side of the book.'],
    ['R4', `Stop at ${rules.stopFraction}× the actual fill, no target.`,
      'Live overnight too: a gap below the stop sells on the first tick after 09:15.'],
    ['R5', `Otherwise sell at ${rules.exitAt} the next trading day.`,
      'Bounded only at the bottom: a late sale is recorded as late, never skipped.'],
    ['R6', 'Each side at most once a day; no re-entry after a stop.', 'Both sides may trigger on the same day.'],
    ['Size', `₹${formatPrice(rules.capitalPerLot)} of equity per lot, at most ${rules.maxLots} lots.`,
      'Read once at the mark, so it falls after losses and grows after gains.'],
  ];
  return (
    <Stack spacing={2}>
      <Alert severity="info" variant="outlined">
        These are Sanket Thakar&apos;s rules as written, and nothing on this page or any other can change them. The values
        come from the strategy&apos;s configuration file. Paper only: this application cannot place a real order.
      </Alert>
      <TableContainer component={Paper} variant="outlined">
        <Table size="small">
          <TableBody>
            {rows.map(([key, rule, note]) => (
              <TableRow key={key}>
                <TableCell sx={{ width: 64 }}><strong>{key}</strong></TableCell>
                <TableCell>{rule}</TableCell>
                <TableCell><Typography variant="body2" color="text.secondary">{note}</Typography></TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
      <DayTimeline rules={rules} />
    </Stack>
  );
}

function DayTimeline({ rules }) {
  const theme = useTheme();
  const marks = [
    ['08:45', 'pre-flight', 45],
    [rules.markAt, 'mark', 95],
    ['15:30', 'untriggered end', 455],
    [rules.exitAt, 'next day: sell', 560],
  ];
  return (
    <Paper variant="outlined" sx={{ p: 1.5 }}>
      <Typography variant="caption" color="text.secondary">One trade, from mark to exit</Typography>
      <svg viewBox="0 0 640 90" width="100%" height="90" role="img" aria-label="Day timeline">
        <rect x="95" y="38" width="360" height="10" fill={theme.palette.action.selected} />
        <rect x="455" y="38" width="105" height="10" fill={theme.palette.action.hover} />
        <text x="275" y="64" textAnchor="middle" fontSize="11" fill={theme.palette.text.secondary}>
          trigger live; stop live once bought
        </text>
        <text x="507" y="64" textAnchor="middle" fontSize="11" fill={theme.palette.text.secondary}>held overnight</text>
        {marks.map(([time, label, x]) => (
          <g key={label}>
            <line x1={x} x2={x} y1="28" y2="56" stroke={theme.palette.primary.main} strokeWidth="2" />
            <text x={x} y="20" textAnchor="middle" fontSize="11" fill={theme.palette.text.primary}>{time}</text>
            <text x={x} y="82" textAnchor="middle" fontSize="10" fill={theme.palette.text.secondary}>{label}</text>
          </g>
        ))}
      </svg>
    </Paper>
  );
}

function HealthTab({ health, error }) {
  if (error) return <Alert severity="error">{error}</Alert>;
  if (!health) return <CircularProgress size={24} />;
  const watcher = health.watcher || {};
  const pre = health.preflight;
  const line = (label, value) => (
    <TableRow><TableCell sx={{ width: 240 }}>{label}</TableCell><TableCell>{value ?? dash}</TableCell></TableRow>
  );
  const run = (one) => (one ? `${one.date} · ${one.status} · ${one.message || ''}` : 'never ran');
  return (
    <Stack spacing={2}>
      <TableContainer component={Paper} variant="outlined">
        <Table size="small">
          <TableBody>
            {line('Leg watcher', watcher.running ? 'running' : 'NOT running')}
            {line('Last watcher pass', watcher.lastPassAt ? formatIstDateTime(watcher.lastPassAt) : 'no pass yet (outside market hours, or disabled)')}
            {line('Watching / held', `${watcher.watching ?? dash} / ${watcher.held ?? dash}`)}
            {line('Triggers / stops seen', `${watcher.triggers ?? 0} / ${watcher.stops ?? 0}`)}
            {line('Watcher error', watcher.lastError)}
            {line('Pre-flight', pre ? `${pre.day}: ${pre.ok ? 'OK' : pre.problems.join('; ')}${pre.masterRefreshed ? ' (master refreshed)' : ''}` : 'not run in this process')}
            {line('Last mark', run(health.lastRuns?.mark))}
            {line('Last exit', run(health.lastRuns?.exit))}
            {line('Last close-out', run(health.lastRuns?.close))}
            {line('Contracts on the feed', health.pins.length ? health.pins.join(', ') : 'none')}
            {line('Missed sessions', health.missed.length ? health.missed.map((m) => m.sessions.join(', ')).join('; ') : 'none detected')}
          </TableBody>
        </Table>
      </TableContainer>
      <Typography variant="subtitle2">Held legs and when their exit is due</Typography>
      <LegTable legs={health.heldLegs} showDay empty="Nothing is held." />
      <Typography variant="subtitle2">Scheduled runs (this process)</Typography>
      <Table size="small">
        <TableBody>
          {health.schedulerRuns.length ? health.schedulerRuns.map((one) => (
            <TableRow key={`${one.kind}${one.atIst}`}>
              <TableCell>{formatIstDateTime(one.atIst)}</TableCell>
              <TableCell>{one.kind}</TableCell>
              <TableCell><ToneChip label={one.ok ? 'OK' : 'FAILED'} tone={one.ok ? 'done' : 'problem'} /></TableCell>
              <TableCell>{one.detail}</TableCell>
            </TableRow>
          )) : <TableRow><TableCell>No run since this process started.</TableCell></TableRow>}
        </TableBody>
      </Table>
      {health.notes.map((note) => <Alert key={note} severity="info" variant="outlined">{note}</Alert>)}
    </Stack>
  );
}
