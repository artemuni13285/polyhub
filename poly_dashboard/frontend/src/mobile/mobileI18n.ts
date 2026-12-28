import type { LangCode } from '../i18n';

export interface MobileStrings {
  tabs: {
    portfolio: string;
    deals: string;
    wallet: string;
    assistant: string;
    more: string;
  };
  header: {
    paperAccount: string;
    liveDryRunAccount: string;
    liveAccount: string;
    online: string;
    offline: string;
    syncing: string;
    refresh: string;
    backToPortfolio: string;
  };
  portfolio: {
    free: string;
    inDeals: string;
    quickDeals: string;
    quickWallet: string;
    quickAi: string;
    strategies: string;
    activeCount: string;
    upcomingTitle: string;
    allSettlements: string;
    noSettlements: string;
    noSettlingDeals: string;
    noClosedDeals: string;
    feedTabOpen: string;
    feedTabSettling: string;
    feedTabClosed: string;
    entryShort: string;
    payoutShort: string;
    winChance: string;
    revenueShort: string;
    ifWon: string;
    deposit: string;
    realized: string;
    floating: string;
    onlyMicroLive: string;
    notInCapital: string;
    dryRunBanner: string;
    dryRunBannerDesc: string;
    includeDryRun: string;
    chartRealizedLegend: string;
    chartMtmLegend: string;
    chartTooltipRealized: string;
    chartTooltipMtm: string;
    chartInPlayAtTime: string;
    chartMtmNotRecorded: string;
  };
  strategy: {
    pause: string;
    start: string;
    tabPositions: string;
    tabMetrics: string;
    tabWhales: string;
    tabLimits: string;
    openPositions: string;
    closedPositions: string;
    noOpenPositions: string;
    noClosedPositions: string;
    stake: string;
    entryNow: string;
    payout: string;
    techDetails: string;
    dockerContainer: string;
    containerStatus: string;
    resources: string;
    database: string;
    updatedAt: string;
    pauseReason: string;
    skipsSummary: string;
    noSkips: string;
    whalesFilterAll: string;
    whalesFilterTop: string;
    whalesFilterLowSample: string;
    whalesFilterWeak: string;
    whaleEnabled: string;
    whaleDisabled: string;
    saveLimits: string;
    savingLimits: string;
    resetLimits: string;
    restartAfterSave: string;
    confirmLimitsTitle: string;
    confirmLimitsApply: string;
    riskIncreasedWarn: string;
    noChanges: string;
    weatherHorizons: string;
    calibratedAirports: string;
    cryptoAssets: string;
    arbPairsSummary: string;
    arbConfirmedShort: string;
    arbRejectedShort: string;
    arbNegRiskShort: string;
    bondsVerifSummary: string;
    bondsApprovedShort: string;
    bondsHighRiskShort: string;
    bondsPrefilterShort: string;
    trackersSummary: string;
    trackersEventsShort: string;
    trackersStaleShort: string;
    trackersTpShort: string;
    makerSummary: string;
    makerTodayShort: string;
    makerPaidShort: string;
    makerAdverseShort: string;
    makerMergeShort: string;
    makerCbShort: string;
    makerSlotsTitle: string;
    makerDailyTitle: string;
    vertexToday: string;
  };
  deals: {
    filterOpen: string;
    filterClosed: string;
    filterUpcoming: string;
    allStrategies: string;
    searchPlaceholder: string;
    emptyOpen: string;
    emptyClosed: string;
    emptyUpcoming: string;
    upcomingAll: string;
    upcoming24h: string;
    upcomingSettling: string;
  };
  wallet: {
    title: string;
    usdcBalance: string;
    polBalance: string;
    refreshBalance: string;
    readinessTitle: string;
    proxyTitle: string;
    proxyAllowed: string;
    proxyBlocked: string;
    proxyChecking: string;
    checkProxy: string;
    limitsTitle: string;
    tradingModeTitle: string;
    connectWallet: string;
    disconnectWallet: string;
    saveLimits: string;
    saved: string;
    allowancesOk: string;
    allowancesNeeded: string;
  };
  assistant: {
    title: string;
    subtitlePaper: string;
    subtitleLive: string;
    welcomePaper: string;
    welcomeLive: string;
    placeholder: string;
    clearHistory: string;
    rateLimited: string;
    sendError: string;
    thinking: string;
    quickPaper: string[];
    quickLive: string[];
  };
  more: {
    title: string;
    appearance: string;
    themeLabel: string;
    dark: string;
    light: string;
    languageLabel: string;
    timezoneLabel: string;
    interfaceTitle: string;
    openDesktop: string;
    openDesktopDesc: string;
    returnToMobile: string;
    systemTitle: string;
    containersTitle: string;
    showAllContainers: string;
    showBotContainers: string;
    logout: string;
    uptime: string;
    proxyLabel: string;
    syncLatency: string;
  };
}

const RU_MOBILE: MobileStrings = {
  tabs: {
    portfolio: 'Портфель',
    deals: 'Сделки',
    wallet: 'Кошелёк',
    assistant: 'Ассистент',
    more: 'Ещё',
  },
  header: {
    paperAccount: 'Счёт Paper',
    liveDryRunAccount: 'Счёт Live · Dry-Run',
    liveAccount: 'Live · Micro-Live',
    online: 'Онлайн',
    offline: 'Офлайн',
    syncing: 'Обновление',
    refresh: 'Обновить',
    backToPortfolio: 'Портфель',
  },
  portfolio: {
    free: 'Свободно',
    inDeals: 'В сделках',
    quickDeals: 'Сделки',
    quickWallet: 'Кошелёк',
    quickAi: 'AI-разбор',
    strategies: 'Стратегии',
    activeCount: 'активны',
    upcomingTitle: 'Лента сделок',
    allSettlements: 'Все сделки',
    noSettlements: 'Открытых сделок пока нет',
    noSettlingDeals: 'Нет сделок на расчёте',
    noClosedDeals: 'Закрытых сделок пока нет',
    feedTabOpen: 'Открытые',
    feedTabSettling: 'Расчёт',
    feedTabClosed: 'Закрытые',
    entryShort: 'вход',
    payoutShort: 'выплата',
    winChance: 'Шанс',
    revenueShort: 'выручка',
    ifWon: 'при победе',
    deposit: 'Депозит',
    realized: 'Зафикс.',
    floating: 'В игре',
    onlyMicroLive: 'Только MICRO_LIVE',
    notInCapital: 'не учитывается в капитале',
    dryRunBanner: 'DRY-RUN · тестовый баланс',
    dryRunBannerDesc: 'Виртуальный баланс — не входит в сводный капитал MICRO_LIVE.',
    includeDryRun: '+ DRY-RUN',
    chartRealizedLegend: 'По факту (закрытые)',
    chartMtmLegend: 'С учётом открытых (MTM)',
    chartTooltipRealized: 'По факту',
    chartTooltipMtm: 'С открытыми (MTM)',
    chartInPlayAtTime: 'в игре на тот момент',
    chartMtmNotRecorded: 'MTM-снимок не велся',
  },
  strategy: {
    pause: 'Пауза',
    start: 'Старт',
    tabPositions: 'Позиции',
    tabMetrics: 'Показатели',
    tabWhales: 'Киты',
    tabLimits: 'Лимиты',
    openPositions: 'Открытые',
    closedPositions: 'Закрытые',
    noOpenPositions: 'Нет открытых позиций',
    noClosedPositions: 'Закрытых сделок пока нет',
    stake: 'Ставка',
    entryNow: 'Вход → сейчас',
    payout: 'Выплата',
    techDetails: 'Технические детали',
    dockerContainer: 'Контейнер',
    containerStatus: 'Статус Docker',
    resources: 'Ресурсы',
    database: 'База данных',
    updatedAt: 'Обновлено',
    pauseReason: 'Причина паузы',
    skipsSummary: 'Пропуски сигналов',
    noSkips: 'Пропусков не зафиксировано',
    whalesFilterAll: 'Все',
    whalesFilterTop: 'Топ',
    whalesFilterLowSample: 'Мало сделок',
    whalesFilterWeak: 'Слабые',
    whaleEnabled: 'Включён',
    whaleDisabled: 'Выкл',
    saveLimits: 'Сохранить лимиты',
    savingLimits: 'Сохраняем…',
    resetLimits: 'Сбросить',
    restartAfterSave: 'Перезапустить бота после сохранения',
    confirmLimitsTitle: 'Применить новые лимиты?',
    confirmLimitsApply: 'Применить',
    riskIncreasedWarn: 'Риск-лимиты увеличены — перепроверьте значения',
    noChanges: 'Изменений пока нет',
    weatherHorizons: 'Горизонты позиций',
    calibratedAirports: 'Калибровка аэропортов',
    cryptoAssets: 'Экспозиция по активам',
    arbPairsSummary: 'Логические пары (Vertex AI) и NegRisk',
    arbConfirmedShort: 'Подтверждено пар',
    arbRejectedShort: 'Отклонено пар',
    arbNegRiskShort: 'NegRisk бакеты',
    bondsVerifSummary: 'Верификация факта (Vertex AI Grounding) и UMA',
    bondsApprovedShort: 'Одобрено',
    bondsHighRiskShort: 'Риск спора',
    bondsPrefilterShort: 'Префильтр',
    trackersSummary: 'Счётчики XTracker и модель Negative Binomial',
    trackersEventsShort: 'Окон live',
    trackersStaleShort: 'Фильтр / край',
    trackersTpShort: 'Модельный TP',
    makerSummary: 'Мейкер · Liquidity Rewards (s = 0.50v)',
    makerTodayShort: 'Сегодня / $1',
    makerPaidShort: 'Выплачено',
    makerAdverseShort: 'Adverse PnL',
    makerMergeShort: 'Merge PnL',
    makerCbShort: 'CB-стопы',
    makerSlotsTitle: '5 активных рынков',
    makerDailyTitle: 'Дневные выплаты (UTC)',
    vertexToday: 'Vertex AI сегодня',
  },
  deals: {
    filterOpen: 'Открытые',
    filterClosed: 'Закрытые',
    filterUpcoming: 'Расчёт',
    allStrategies: 'Все',
    searchPlaceholder: 'Поиск по рынку…',
    emptyOpen: 'Открытых сделок нет — весь капитал свободен',
    emptyClosed: 'Закрытых сделок пока нет',
    emptyUpcoming: 'Нет сделок на расчёте',
    upcomingAll: 'Все',
    upcoming24h: '24ч',
    upcomingSettling: 'Расчёт',
  },
  wallet: {
    title: 'Кошелёк и Live',
    usdcBalance: 'Баланс pUSD',
    polBalance: 'POL (газ)',
    refreshBalance: 'Обновить баланс',
    readinessTitle: 'Готовность к Micro-Live',
    proxyTitle: 'Прокси и геоблок',
    proxyAllowed: 'ALLOWED',
    proxyBlocked: 'BLOCKED',
    proxyChecking: 'Проверка…',
    checkProxy: 'Проверить',
    limitsTitle: 'Лимиты риска Live',
    tradingModeTitle: 'Режим исполнения',
    connectWallet: 'Подключить кошелёк',
    disconnectWallet: 'Отключить',
    saveLimits: 'Сохранить лимиты',
    saved: 'Лимиты сохранены',
    allowancesOk: 'Активны',
    allowancesNeeded: 'Нужен Approve',
  },
  assistant: {
    title: 'Ассистент PolyHub',
    subtitlePaper: 'Vertex AI · Paper-контур',
    subtitleLive: 'Vertex AI · Live-контур',
    welcomePaper:
      'Вижу все активные Paper-стратегии, открытые и закрытые сделки, рейтинг китов и фильтры рынков. Выберите быстрый вопрос или напишите свой.',
    welcomeLive:
      'Контекст изолирован под Live-контур: вижу live-стратегии, белый список китов, прокси и риск-лимиты. Чем помочь?',
    placeholder: 'Спросите про портфель или стратегию…',
    clearHistory: 'Очистить',
    rateLimited: 'Слишком частые запросы. Подождите минуту.',
    sendError: 'Не удалось получить ответ. Попробуйте снова.',
    thinking: 'Анализирую портфель…',
    quickPaper: [
      'Итоги за 24ч',
      'Где сейчас убытки и почему?',
      'Аудит китов и стратегий',
      'Что подкрутить до Micro-Live?',
    ],
    quickLive: [
      'Итоги Live за 24ч',
      'Разбор открытых сделок Live',
      'Проверка лимитов и прокси',
      'Какие киты сейчас лучшие?',
    ],
  },
  more: {
    title: 'Ещё',
    appearance: 'Оформление и язык',
    themeLabel: 'Тема',
    dark: 'Тёмная',
    light: 'Светлая',
    languageLabel: 'Язык',
    timezoneLabel: 'Часовой пояс',
    interfaceTitle: 'Режим интерфейса',
    openDesktop: 'Открыть ПК-версию',
    openDesktopDesc: 'Переключиться на полный десктопный кабинет',
    returnToMobile: 'Мобильная версия',
    systemTitle: 'Сервер VPS',
    containersTitle: 'Контейнеры Docker',
    showAllContainers: 'Все контейнеры',
    showBotContainers: 'Только боты',
    logout: 'Выйти из аккаунта',
    uptime: 'Аптайм',
    proxyLabel: 'Гео / Прокси',
    syncLatency: 'Задержка',
  },
};

const EN_MOBILE: MobileStrings = {
  tabs: {
    portfolio: 'Portfolio',
    deals: 'Trades',
    wallet: 'Wallet',
    assistant: 'Assistant',
    more: 'More',
  },
  header: {
    paperAccount: 'Paper Account',
    liveDryRunAccount: 'Live · Dry-Run',
    liveAccount: 'Live · Micro-Live',
    online: 'Online',
    offline: 'Offline',
    syncing: 'Syncing',
    refresh: 'Refresh',
    backToPortfolio: 'Portfolio',
  },
  portfolio: {
    free: 'Free',
    inDeals: 'In trades',
    quickDeals: 'Trades',
    quickWallet: 'Wallet',
    quickAi: 'AI Review',
    strategies: 'Strategies',
    activeCount: 'active',
    upcomingTitle: 'Trade Feed',
    allSettlements: 'All trades',
    noSettlements: 'No open deals yet',
    noSettlingDeals: 'No deals currently settling',
    noClosedDeals: 'No closed deals yet',
    feedTabOpen: 'Open',
    feedTabSettling: 'Settling',
    feedTabClosed: 'Closed',
    entryShort: 'entry',
    payoutShort: 'payout',
    winChance: 'Win chance',
    revenueShort: 'payout',
    ifWon: 'if won',
    deposit: 'Deposit',
    realized: 'Realized',
    floating: 'Floating',
    onlyMicroLive: 'MICRO_LIVE only',
    notInCapital: 'excluded from capital',
    dryRunBanner: 'DRY-RUN · test balance',
    dryRunBannerDesc: 'Virtual balance — excluded from total MICRO_LIVE capital.',
    includeDryRun: '+ DRY-RUN',
    chartRealizedLegend: 'Actual (closed)',
    chartMtmLegend: 'Incl. open (MTM)',
    chartTooltipRealized: 'Actual',
    chartTooltipMtm: 'Incl. open (MTM)',
    chartInPlayAtTime: 'in play at that time',
    chartMtmNotRecorded: 'MTM snapshot not recorded',
  },
  strategy: {
    pause: 'Pause',
    start: 'Start',
    tabPositions: 'Positions',
    tabMetrics: 'Metrics',
    tabWhales: 'Whales',
    tabLimits: 'Limits',
    openPositions: 'Open',
    closedPositions: 'Closed',
    noOpenPositions: 'No open positions',
    noClosedPositions: 'No closed trades yet',
    stake: 'Stake',
    entryNow: 'Entry → now',
    payout: 'Payout',
    techDetails: 'Technical details',
    dockerContainer: 'Container',
    containerStatus: 'Docker status',
    resources: 'Resources',
    database: 'Database',
    updatedAt: 'Updated',
    pauseReason: 'Pause reason',
    skipsSummary: 'Skipped signals',
    noSkips: 'No skips recorded',
    whalesFilterAll: 'All',
    whalesFilterTop: 'Top',
    whalesFilterLowSample: 'Low sample',
    whalesFilterWeak: 'Weak',
    whaleEnabled: 'Active',
    whaleDisabled: 'Off',
    saveLimits: 'Save limits',
    savingLimits: 'Saving…',
    resetLimits: 'Reset',
    restartAfterSave: 'Restart bot after saving',
    confirmLimitsTitle: 'Apply updated limits?',
    confirmLimitsApply: 'Apply',
    riskIncreasedWarn: 'Risk limits increased — double check values',
    noChanges: 'No pending changes',
    weatherHorizons: 'Position horizons',
    calibratedAirports: 'Calibrated airports',
    cryptoAssets: 'Asset exposure',
    arbPairsSummary: 'Logical Pairs (Vertex AI) & NegRisk',
    arbConfirmedShort: 'Confirmed pairs',
    arbRejectedShort: 'Rejected pairs',
    arbNegRiskShort: 'NegRisk baskets',
    bondsVerifSummary: 'Fact & UMA Verification (Vertex AI Grounding)',
    bondsApprovedShort: 'Approved',
    bondsHighRiskShort: 'High risk',
    bondsPrefilterShort: 'Prefilter',
    trackersSummary: 'XTracker Counters & Negative Binomial',
    trackersEventsShort: 'Live windows',
    trackersStaleShort: 'Stale / edge',
    trackersTpShort: 'Model TP',
    makerSummary: 'Maker Rewards (s = 0.50v)',
    makerTodayShort: 'Today / $1',
    makerPaidShort: 'Paid Total',
    makerAdverseShort: 'Adverse PnL',
    makerMergeShort: 'Merge PnL',
    makerCbShort: 'CB Hits',
    makerSlotsTitle: '5 Active Markets',
    makerDailyTitle: 'Daily Rewards (UTC)',
    vertexToday: 'Vertex AI today',
  },
  deals: {
    filterOpen: 'Open',
    filterClosed: 'Closed',
    filterUpcoming: 'Settling',
    allStrategies: 'All',
    searchPlaceholder: 'Search markets…',
    emptyOpen: 'No open trades — all capital is free',
    emptyClosed: 'No closed trades yet',
    emptyUpcoming: 'No deals currently settling',
    upcomingAll: 'All',
    upcoming24h: '24h',
    upcomingSettling: 'Settling',
  },
  wallet: {
    title: 'Wallet & Live',
    usdcBalance: 'pUSD Balance',
    polBalance: 'POL (gas)',
    refreshBalance: 'Refresh balance',
    readinessTitle: 'Micro-Live Readiness',
    proxyTitle: 'Proxy & geoblock',
    proxyAllowed: 'ALLOWED',
    proxyBlocked: 'BLOCKED',
    proxyChecking: 'Checking…',
    checkProxy: 'Check',
    limitsTitle: 'Live risk limits',
    tradingModeTitle: 'Execution mode',
    connectWallet: 'Connect wallet',
    disconnectWallet: 'Disconnect',
    saveLimits: 'Save limits',
    saved: 'Limits saved',
    allowancesOk: 'Active',
    allowancesNeeded: 'Approve needed',
  },
  assistant: {
    title: 'PolyHub Assistant',
    subtitlePaper: 'Vertex AI · Paper contour',
    subtitleLive: 'Vertex AI · Live contour',
    welcomePaper:
      'I see all active Paper strategies, open/closed positions, whale rankings, and market filters. Pick a quick prompt or ask anything.',
    welcomeLive:
      'Context is scoped to the Live contour: live strategies, whale whitelist, proxy, and risk limits. How can I help?',
    placeholder: 'Ask about portfolio or strategy…',
    clearHistory: 'Clear',
    rateLimited: 'Rate limit reached. Please wait a minute.',
    sendError: 'Could not get a reply. Please retry.',
    thinking: 'Analyzing portfolio…',
    quickPaper: [
      '24h summary',
      'Where are losses right now?',
      'Audit whales and strategies',
      'What to tune before Micro-Live?',
    ],
    quickLive: [
      'Live 24h summary',
      'Review open Live trades',
      'Check limits and proxy',
      'Top performing whales',
    ],
  },
  more: {
    title: 'More',
    appearance: 'Appearance & language',
    themeLabel: 'Theme',
    dark: 'Dark',
    light: 'Light',
    languageLabel: 'Language',
    timezoneLabel: 'Timezone',
    interfaceTitle: 'Display mode',
    openDesktop: 'Open Desktop version',
    openDesktopDesc: 'Switch to the full desktop dashboard',
    returnToMobile: 'Mobile version',
    systemTitle: 'VPS Server',
    containersTitle: 'Docker Containers',
    showAllContainers: 'All containers',
    showBotContainers: 'Bots only',
    logout: 'Sign out',
    uptime: 'Uptime',
    proxyLabel: 'Geo / Proxy',
    syncLatency: 'Latency',
  },
};

export function getMobileStrings(lang: LangCode): MobileStrings {
  if (lang === 'ru') return RU_MOBILE;
  return EN_MOBILE;
}
