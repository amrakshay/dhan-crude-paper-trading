import ShowChartIcon from '@mui/icons-material/ShowChart';
import TableChartIcon from '@mui/icons-material/TableChart';
import AccountBalanceWalletIcon from '@mui/icons-material/AccountBalanceWallet';
import ReceiptLongIcon from '@mui/icons-material/ReceiptLong';
import AssessmentIcon from '@mui/icons-material/Assessment';
import StickyNote2Icon from '@mui/icons-material/StickyNote2';
import GroupIcon from '@mui/icons-material/Group';
import SettingsIcon from '@mui/icons-material/Settings';
import MonitorHeartIcon from '@mui/icons-material/MonitorHeart';
import AccountBalanceIcon from '@mui/icons-material/AccountBalance';
import TuneIcon from '@mui/icons-material/Tune';
import AutoModeIcon from '@mui/icons-material/AutoMode';
import NightsStayIcon from '@mui/icons-material/NightsStay';
import HubIcon from '@mui/icons-material/Hub';
import EventAvailableIcon from '@mui/icons-material/EventAvailable';
import CompressIcon from '@mui/icons-material/Compress';
import ContentCopyIcon from '@mui/icons-material/ContentCopy';
import CandlestickChartIcon from '@mui/icons-material/CandlestickChart';
import BoltIcon from '@mui/icons-material/Bolt';

/**
 * Every page the app has. Which of them a given role actually sees is decided
 * on the server -- `conf/role-pages.json` intersected with the pages the
 * enabled strategies and capabilities grant -- and delivered with the session;
 * see AuthContext's `pages`. The paths here must match that file.
 *
 * That intersection is the ONLY gating mechanism. Do not add a second check
 * here for a disabled strategy: `pages` already reflects it.
 *
 * Filtering this list is presentation, not access control: the API refuses a
 * ROLE_USER calling the settings endpoints whatever the sidebar shows.
 */
export const navigationItems = [
  // Named for what it actually shows: ONE strategy's front contract. It is
  // granted by the `live-price` capability, which only MCX Crude Options
  // declares, so switching that strategy off takes this out of the sidebar.
  { path: '/live', label: 'Crude Oil', icon: ShowChartIcon },
  { path: '/chain', label: 'Option Chain', icon: TableChartIcon },
  // NSE index and stock options, any underlying. Granted by the
  // `options-trader` capability, which only the NSE Options Trader declares.
  { path: '/options', label: 'Options Trader', icon: CandlestickChartIcon },
  { path: '/positions', label: 'Positions', icon: AccountBalanceWalletIcon },
  { path: '/orders', label: 'Order History', icon: ReceiptLongIcon },
  { path: '/portfolios', label: 'Portfolios', icon: AccountBalanceIcon },
  { path: '/reports', label: 'P&L Reports', icon: AssessmentIcon },
  { path: '/notes', label: 'Trade Notes', icon: StickyNote2Icon },
  // Not a strategy and not gated by any toggle: it places no orders and its
  // record is history. Granted to both roles; the three actions on it are
  // admin-only and the API enforces that independently.
  { path: '/ipo', label: 'IPO Dashboard', icon: EventAvailableIcon },
  { path: '/swing', label: 'Swing Momentum', icon: AutoModeIcon },
  { path: '/btst', label: 'BTST Overnight', icon: NightsStayIcon },
  // NIFTY weekly options bought on a +50% jump from 09:20 and held overnight.
  { path: '/btst-options', label: 'BTST Options', icon: BoltIcon },
  { path: '/vcp', label: 'VCP Swing', icon: CompressIcon },
  // Copies the real Dhan account's NIFTY option fills (Zen) into paper.
  { path: '/mirror', label: 'Zen Credit Spread', icon: ContentCopyIcon },
  { path: '/users', label: 'Users', icon: GroupIcon },
  { path: '/strategies', label: 'Strategies & Features', icon: TuneIcon },
  // Anything this application authenticates to and calls over the network.
  // Admin-only, and NOT strategy-gated: it is how you fix the credentials the
  // strategies run on, so a toggle must never be able to hide it.
  { path: '/connections', label: 'Connections', icon: HubIcon },
  { path: '/settings', label: 'Settings', icon: SettingsIcon },
  { path: '/health', label: 'System Health', icon: MonitorHeartIcon },
];

/**
 * Pages that are reachable but deliberately NOT in the sidebar.
 *
 * Profile lives in the header's account menu instead, beside the signed-in
 * name -- that is where a person looks for their own account, and it is one
 * fewer permanent row in a list of pages about trading. It is still a real
 * route with a real `RoleRoute` gate; this only keeps it out of the rail.
 */
export const pagesOutsideTheSidebar = ['/profile'];

/** The sidebar for a role, in the order declared above. */
export function visibleNavigationItems(pages) {
  if (!pages || pages.length === 0) return [];
  return navigationItems.filter((item) => pages.includes(item.path));
}
