import { useEffect, useMemo, useState } from 'react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import { useArchive, useMatchAnalysis, useMatchCore, useMatchHistory, useMatches, usePredict } from '../../hooks/queries'
import { useAppState } from '../../state/AppState'
import { computeImpliedProbs, pct } from '../../lib/util'
import { kickoffTime, shortDate } from '../../lib/format'
import { fixtureStatus } from '../../lib/fixture-status.mjs'
import type { BotKey, Match, Prediction, ProcessingPayload, TeamForm, TeamFormMatch, MatchLineup, MatchPlayer } from '../../lib/types'
import { FormBadges, TeamLogo } from '../../components/shared/Badges'
import { MatchHintCard } from '../../components/shared/MatchHintCard'
import { MatchDataStatus } from '../../components/shared/MatchDataStatus'
import { SharedTipEditor } from '../../components/shared/SharedTipEditor'
import { OutcomeBar } from '../../components/shared/OutcomeBar'
import { PageTransition } from '../../components/shared/PageTransition'
import { QueryState } from '../../components/shared/QueryState'
import { ChartSkeleton, Skeleton } from '../../components/shared/Skeleton'
import { GlassCard, SectionTitle } from '../../components/shared/GlassCard'
import { ViewPanel, ViewTabs } from '../../components/shared/ViewTabs'
import { useView } from '../../hooks/useView'
import { OddsHistory } from './OddsHistory'
import { ClubTeamFormHistory } from '../team-form/ClubTeamFormHistory'
import { verifiedClubFormMatches } from '../../lib/team-form.mjs'
import { lineupState } from '../../lib/match-intelligence.mjs'
import { lineupRows } from '../../lib/lineup-layout.mjs'
import { ScoreHeatmap } from './ScoreHeatmap'
import { formatObservedAt } from './detail-form.mjs'
import { rankedTipInsights, recentFormSummary, matchLoadSummary, playerFormStatusMessage, playerFormSummary, teamHistoryAnalysis, teamHistoryMetrics } from '../../lib/tip-insights.mjs'
import { mergeMatchAnalysis } from '../../lib/match-detail.mjs'
import { getSavedTipForMatch } from '../../lib/shared-tips.mjs'
import './match-detail.css'

const BOT_LABELS: Record<BotKey, string> = {
  broker: 'Broker',
  professor: 'Professor',
  sniper: 'X-Sniper',
  gambler: 'Zocker',
}

const stageLabels: Record<string, string> = {
  'League stage': 'Ligaphase',
  league: 'Ligaphase',
  group: 'Gruppenphase',
  'Round of 16': 'Achtelfinale',
  'Quarter-finals': 'Viertelfinale',
  'Semi-finals': 'Halbfinale',
  'Final': 'Finale',
}

const MATCH_VIEWS = [
  { value: 'overview', label: 'Überblick' },
  { value: 'form', label: 'Form' },
  { value: 'lineups', label: 'Aufstellungen' },
  { value: 'market', label: 'Markt' },
  { value: 'model', label: 'Modelldaten' },
] as const

type MatchView = typeof MATCH_VIEWS[number]['value']

function outcomeSourceLabel(sourceMode?: string | null, source?: string | null) {
  if (sourceMode === 'odds+elo') return 'Buchmacherquoten + Elo-Modell'
  if (sourceMode === 'odds-only') return 'Buchmacherquoten'
  if (sourceMode === 'elo-only') return 'Elo-Modell'
  if (sourceMode === 'team-strength') return source === 'past_goals' ? 'Tormodell aus früheren Ergebnissen' : 'Tormodell aus Toren und xG'
  if (source === 'odds_api') return 'The Odds API'
  if (source === 'clubelo') return 'ClubElo'
  if (source === 'api_football') return 'API-Football'
  return 'Gespeicherte Modellwerte'
}

function stageLabel(stage?: string) {
  if (!stage) return 'Spiel'
  return stageLabels[stage] ?? stage.replaceAll('_', ' ')
}

function matchStatusLabel(match: Match, now: number) {
  const status = fixtureStatus(match, now)
  return {
    upcoming: 'Bevorstehend',
    played: 'Abgeschlossen',
    pending: 'Ergebnis ausstehend',
    unscheduled: 'Anstoßzeit offen',
  }[status]
}

function TeamFormHistory({ team, form, kickoff, showHistoricalLineups = true }: { team: string; form?: TeamForm; kickoff?: string; showHistoricalLineups?: boolean }) {
  if (!form?.status && !form?.matches?.length) return null
  const items = form?.matches?.slice(0, 10) ?? []
  const load = matchLoadSummary(form, kickoff)
  const analysis = teamHistoryAnalysis(form)
  const metrics = teamHistoryMetrics(form)
  const playerForm = form?.player_form
  const leagueScoped = form?.scope === 'league'
  const sourceLabel = form?.source === 'espn+fotmob'
    ? 'ESPN + FotMob'
    : form?.source === 'espn'
      ? 'ESPN'
      : form?.source === 'api_football'
        ? 'API-Football'
        : form?.source
  return (
    <section className="rounded-xl border border-line bg-surface p-4 text-left">
      <div className="flex items-start justify-between gap-2">
        <div>
          <h3 className="text-base font-bold text-fg">{team}</h3>
          <p className="mt-1 text-xs text-fg-2">
            {leagueScoped ? 'Letzte erfasste Premier-League-Spiele' : 'Letzte Pflichtspiele · alle Wettbewerbe'}{sourceLabel ? ` · Quelle: ${sourceLabel}` : ''}
          </p>
          {leagueScoped && <p className="mt-1 text-xs text-fg-3">Die Form umfasst nur zuletzt erfasste Premier-League-Spiele, keine anderen Wettbewerbe.</p>}
        </div>
        {form?.status === 'stale' && <span className="text-xs font-semibold text-amber-a">Stand möglicherweise veraltet</span>}
      </div>
      {load ? (
        <p className="mt-3 rounded-lg bg-surface-2 px-3 py-2 text-xs font-semibold text-fg-2">{load}</p>
      ) : items.length > 0 && kickoff && Date.parse(kickoff) > Date.now() ? (
        <p className="mt-3 rounded-lg bg-surface-2 px-3 py-2 text-xs font-semibold text-fg-2">Belastung kurz vor Anpfiff verfügbar</p>
      ) : null}
      {analysis && <p className="mt-3 rounded-lg border border-line bg-surface-2 px-3 py-2 text-xs font-semibold leading-relaxed text-fg">Unsere Analyse: {analysis}</p>}
      {metrics && (
        <dl className="mt-3 grid grid-cols-2 gap-2 text-center">
          <div className="rounded-lg bg-surface-2 px-2 py-2"><dt className="text-[11px] text-fg-3">Tore</dt><dd className="mt-1 font-bold tabular-nums text-fg">{metrics.goalsFor}:{metrics.goalsAgainst}</dd></div>
          <div className="rounded-lg bg-surface-2 px-2 py-2"><dt className="text-[11px] text-fg-3">Ø pro Spiel</dt><dd className="mt-1 font-bold tabular-nums text-fg">{metrics.averageFor.toFixed(1)}:{metrics.averageAgainst.toFixed(1)}</dd></div>
          <div className="rounded-lg bg-surface-2 px-2 py-2"><dt className="text-[11px] text-fg-3">Zu null</dt><dd className="mt-1 font-bold tabular-nums text-fg">{metrics.cleanSheets} von {metrics.matches}</dd></div>
          <div className="rounded-lg bg-surface-2 px-2 py-2"><dt className="text-[11px] text-fg-3">Beide treffen</dt><dd className="mt-1 font-bold tabular-nums text-fg">{metrics.bothTeamsScored} von {metrics.matches}</dd></div>
        </dl>
      )}
      <div className="mt-3 rounded-lg border border-line px-3 py-3">
        <p className="text-xs font-bold uppercase tracking-[0.12em] text-fg-2">Spieler in Form</p>
        {playerForm?.status === 'fresh' && playerForm.players.length ? (
          <ol className="mt-2 space-y-2">
            {playerForm.players.map((player) => (
              <li key={player.id || player.name} className="flex items-start justify-between gap-3 text-sm">
                <span className="font-bold text-fg">{player.name}</span>
                <span className="text-right text-fg-2">{playerFormSummary(player)}</span>
              </li>
            ))}
          </ol>
        ) : (
          <p className="mt-2 text-xs leading-relaxed text-fg-2">{playerFormStatusMessage(playerForm)}{leagueScoped && ' Die letzten Ligaspiele werden schrittweise archiviert; fehlende Werte werden nicht geschätzt.'}</p>
        )}
      </div>
      {items.length ? (
        <ul className="mt-3 space-y-2">
          {items.map((item) => <HistoricalMatchRow key={item.fixture_id} item={item} showLineup={showHistoricalLineups} />)}
        </ul>
      ) : (
        <p className="mt-3 text-sm font-semibold text-fg-2">Form nicht verfügbar</p>
      )}
    </section>
  )
}

function HistoricalMatchRow({ item, showLineup = true }: { item: TeamFormMatch; showLineup?: boolean }) {
  const [open, setOpen] = useState(false)
  const history = useMatchHistory(item.fixture_id, open && showLineup)
  const lineups = Object.entries(history.data?.lineups ?? {})
  const hasCompleteLineups = lineups.length >= 2 && lineups.every(([, lineup]) => lineup.starters.length > 0)
  return (
    <li className="rounded-lg bg-surface-2 px-3 py-2.5 text-sm">
      <div className="flex items-center justify-between gap-3">
        <span className="min-w-0 truncate font-semibold text-fg">{item.opponent_name}</span>
        <span className="shrink-0 font-bold tabular-nums text-fg">{item.score}</span>
      </div>
      <div className="mt-1 flex flex-wrap justify-between gap-x-2 text-xs text-fg-2">
        <span>{item.competition_name} · {item.venue === 'home' ? 'Heim' : 'Auswärts'}</span>
        <span>{shortDate(item.played_at)}</span>
      </div>
      {showLineup && <button type="button" onClick={() => setOpen((value) => !value)} className="mt-2 min-h-9 text-xs font-bold text-accent underline underline-offset-4">
        {open ? 'Aufstellung schließen' : 'Aufstellung ansehen'}
      </button>}
      {open && (
        <div className="mt-3 border-t border-line pt-3">
          {history.isLoading ? <p className="text-xs text-fg-2">Aufstellung wird geladen…</p> : history.error ? (
            <div role="alert" className="text-xs text-fg-2">
              <p>Aufstellung konnte nicht geladen werden. Bitte versuche es erneut.</p>
              <button type="button" onClick={() => { void history.refetch() }} disabled={history.isFetching} className="mt-2 min-h-11 font-semibold text-blue-a underline disabled:opacity-50">Aufstellung erneut laden</button>
            </div>
          ) : hasCompleteLineups ? (
            <div className="grid gap-5">
              {lineups.map(([team, lineup]) => <TeamLineup key={team} team={team} lineup={lineup} />)}
            </div>
          ) : <p className="text-xs leading-relaxed text-fg-2">Diese historische Aufstellung ist noch nicht archiviert. Wir ergänzen sie schrittweise, falls der Anbieter sie bereitstellt.</p>}
        </div>
      )}
    </li>
  )
}

function TeamLineup({ team, lineup }: { team: string; lineup: MatchLineup }) {
  const rows = lineupRows(lineup.starters)
  return (
    <div>
      <h3 className="font-display text-xl font-bold text-fg">{team}</h3>
      <p className="mt-1 text-xs text-fg-2">{lineup.formation ? `Formation: ${lineup.formation}` : 'Formation nicht übermittelt'} · Spieler nach Positionsgruppen</p>
      <div className="relative mt-3 min-h-[30rem] overflow-hidden rounded-2xl border-2 border-white/70 bg-emerald-700 px-2 py-5 shadow-inner">
        <div aria-hidden="true" className="pointer-events-none absolute inset-x-0 top-1/2 border-t-2 border-white/55" />
        <div aria-hidden="true" className="pointer-events-none absolute left-1/2 top-1/2 h-20 w-20 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white/55" />
        <div aria-hidden="true" className="pointer-events-none absolute left-1/2 top-0 h-14 w-36 -translate-x-1/2 border-x-2 border-b-2 border-white/55" />
        <div aria-hidden="true" className="pointer-events-none absolute bottom-0 left-1/2 h-14 w-36 -translate-x-1/2 border-x-2 border-t-2 border-white/55" />
        <ol className="relative z-10 flex min-h-[27.5rem] flex-col justify-around gap-3">
          {rows.map((row) => (
            <li key={row.role}>
              <span className="sr-only">{row.role}</span>
              <ol className="flex items-start justify-around gap-1">
                {row.players.map((player, index) => <PitchPlayer key={player.id || `${player.name}-${index}`} player={player} />)}
              </ol>
            </li>
          ))}
        </ol>
      </div>
      {lineup.substitutes.length > 0 && (
        <details className="mt-3 rounded-xl border border-line px-3 py-2 text-sm text-fg-2">
          <summary className="cursor-pointer font-semibold text-fg">Ersatzbank ({lineup.substitutes.length})</summary>
          <ul className="mt-3 grid gap-2 sm:grid-cols-2">
            {lineup.substitutes.map((player, index) => (
              <li key={player.id || `${player.name}-${index}`} className="flex items-center gap-2 rounded-lg bg-surface-2 px-3 py-2">
                <span className="w-6 text-center font-semibold tabular-nums text-fg-3">{player.jersey || '–'}</span>
                <span className="font-semibold text-fg">{player.name}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}

function PitchPlayer({ player }: { player: MatchPlayer }) {
  const surname = player.name.trim().split(/\s+/).at(-1) || player.name
  return (
    <li className="flex min-w-0 max-w-[5.5rem] flex-1 flex-col items-center text-center text-white">
      <span className="flex h-9 w-9 items-center justify-center rounded-full border-2 border-white bg-emerald-950/80 text-xs font-extrabold shadow-md">{player.jersey || '–'}</span>
      <span className="mt-1 rounded-md bg-emerald-950/85 px-1.5 py-0.5 text-[10px] font-bold leading-tight shadow-sm" title={player.name}>{surname}</span>
    </li>
  )
}

function ClubAnalysisLoadState({ loading, processing, error, errorMessage, isFetching, onRetry }: {
  loading: boolean
  processing?: ProcessingPayload
  error?: unknown
  errorMessage?: string
  isFetching: boolean
  onRetry: () => void
}) {
  if (error || errorMessage) return <div className="rounded-xl border border-amber-a/30 bg-amber-a/5 p-4 text-sm text-fg-2" role="alert">
    <p>{errorMessage ?? 'Zusätzliche Spieldetails konnten nicht geladen werden. Die gespeicherten Kerndaten bleiben verfügbar.'}</p>
    <button type="button" onClick={onRetry} disabled={isFetching} className="mt-2 min-h-11 font-semibold text-blue-a underline disabled:opacity-50">Erneut versuchen</button>
  </div>
  if (processing) return <div className="rounded-xl border border-line bg-surface p-4 text-sm text-fg-2">
    <p role="status">Die zusätzlichen Spieldetails werden vorbereitet. Modelltipp und Chancen bleiben verfügbar.</p>
    <button type="button" onClick={onRetry} disabled={isFetching} className="mt-2 min-h-11 font-semibold text-blue-a underline disabled:opacity-50">Erneut versuchen</button>
  </div>
  if (loading) return <p className="rounded-xl border border-line bg-surface p-4 text-sm text-fg-2" role="status">Zusätzliche Spieldetails werden geladen …</p>
  return null
}

function ClubCoreSummary({ match, tip, probabilities, sourceLabel, observedAt }: {
  match: Match
  tip: string | null
  probabilities: Match['probabilities']
  sourceLabel?: string
  observedAt?: string | null
}) {
  return <section className="match-card mb-4" aria-label="Zuletzt gespeicherte Spielprognose">
    <p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Zuletzt gespeicherter Modelltipp</p>
    <strong className="mt-1 block display-num text-2xl text-fg">{tip ?? '–'}</strong>
    <div className="mt-3"><OutcomeBar probabilities={probabilities} homeTeam={match.home_team} awayTeam={match.away_team} sourceLabel={sourceLabel} observedAt={observedAt} compact basisLabel="Nach 90 Minuten" /></div>
  </section>
}

export function DetailView() {
  const { id } = useParams()
  const navigate = useNavigate()
  const { competition, setSelectedTeams } = useAppState()
  const isPremierLeague = competition === 'epl2026'
  const isClubCompetition = competition === 'epl2026' || competition === 'ucl2026'
  const [showOddsHistory, setShowOddsHistory] = useState(false)
  const location = useLocation()
  const [view, setView] = useView<MatchView>(MATCH_VIEWS.map((item) => item.value), 'overview')
  const backToGames = () => location.state?.fromFixtureList ? navigate(-((location.state.viewDepth ?? 0) + 1)) : navigate('/')
  const matchQuery = useMatches(false, !isClubCompetition)
  const { data: matches, isLoading: matchesLoading, error: matchesError, refetch: retryMatchList } = matchQuery
  const coreQuery = useMatchCore(isClubCompetition ? id : undefined)
  const coreMatch = coreQuery.data
  const needsClubAnalysis = isClubCompetition && (view === 'form' || view === 'lineups' || view === 'model')
  const analysisQuery = useMatchAnalysis(coreMatch?.id, coreMatch?.view_version, id, needsClubAnalysis)
  const analysisMatch = useMemo(
    () => coreMatch && analysisQuery.data ? mergeMatchAnalysis(coreMatch, analysisQuery.data) : null,
    [analysisQuery.data, coreMatch],
  )
  const archive = useArchive(isClubCompetition ? Boolean(coreMatch) : true, isClubCompetition ? coreMatch?.id : undefined)
  const predict = usePredict()
  const loadPrediction = predict.mutate
  const resetPrediction = predict.reset
  const [copyStatus, setCopyStatus] = useState('')
  const [now, setNow] = useState(() => Date.now())
  const listMatch = useMemo(() => matches?.find((item) => item.id === id), [matches, id])
  const match: Match | undefined = isClubCompetition ? analysisMatch ?? coreMatch : listMatch
  const baseMatch: Match | undefined = isClubCompetition ? coreMatch : listMatch
  const retryMatches = isClubCompetition ? coreQuery.refetch : retryMatchList

  useEffect(() => {
    const clock = window.setInterval(() => setNow(Date.now()), 15_000)
    return () => window.clearInterval(clock)
  }, [])

  const isClubMatchUpcoming = Boolean(isClubCompetition && baseMatch && fixtureStatus(baseMatch, now) === 'upcoming')
  const predictionInput = useMemo(() => {
    if (!baseMatch?.raw_match) return undefined
    return {
      targetCompetition: competition,
      match: {
        ...baseMatch.raw_match,
        match_context: baseMatch.match_context ?? baseMatch.context,
        stage: baseMatch.stage,
        tie_id: baseMatch.tie_id,
        leg: baseMatch.leg,
        first_leg_score: baseMatch.first_leg_score,
        extra_time_eligible: baseMatch.extra_time_eligible,
        is_ko_phase: baseMatch.is_ko_phase,
      },
    }
  }, [baseMatch, competition])

  useEffect(() => {
    if (!isClubCompetition) {
      if (predictionInput) loadPrediction(predictionInput)
      return
    }
    resetPrediction()
    if (predictionInput && isClubMatchUpcoming && baseMatch?.calculation_status === 'pending') loadPrediction(predictionInput)
    return () => resetPrediction()
  }, [baseMatch?.calculation_status, isClubCompetition, isClubMatchUpcoming, loadPrediction, predictionInput, resetPrediction])

  if (isClubCompetition && !coreMatch && coreQuery.error) {
    const notFound = coreQuery.error instanceof Error && coreQuery.error.message.startsWith('404')
    return <PageTransition><button type="button" onClick={backToGames} className="mb-2 min-h-11 text-sm font-semibold text-blue-a hover:underline">← Zurück zur Übersicht</button><QueryState
      title={notFound ? 'Spiel nicht gefunden' : 'Spiel konnte nicht geladen werden'}
      message={notFound ? 'Dieses Spiel ist nicht vorhanden. Kehre zur Übersicht zurück und wähle ein anderes Spiel.' : 'Die gespeicherten Spielinformationen sind gerade nicht erreichbar.'}
      onRetry={notFound ? undefined : () => { void retryMatches() }}
    /></PageTransition>
  }
  if (isClubCompetition && !coreMatch && coreQuery.processing) {
    return <PageTransition><button type="button" onClick={backToGames} className="mb-2 min-h-11 text-sm font-semibold text-blue-a hover:underline">← Zurück zur Übersicht</button><div className="rounded-xl border border-line bg-surface p-4 text-sm text-fg-2"><p role="status">Die gespeicherten Spieldetails werden vorbereitet.</p><button type="button" onClick={() => { void retryMatches() }} disabled={coreQuery.isFetching} className="mt-2 min-h-11 font-semibold text-blue-a underline disabled:opacity-50">Erneut versuchen</button></div></PageTransition>
  }
  if (isClubCompetition && !coreMatch && coreQuery.isLoading) {
    return <PageTransition><div className="space-y-4"><Skeleton className="h-8 w-40" /><ChartSkeleton /><Skeleton className="h-32 w-full" /></div></PageTransition>
  }
  if (!isClubCompetition && !matches && matchesError) {
    return <PageTransition><QueryState title="Spiele konnten nicht geladen werden" message="Die Spielinformationen sind gerade nicht erreichbar. Bitte versuche es erneut." onRetry={() => { void retryMatches() }} /></PageTransition>
  }
  if (!isClubCompetition && !matches && matchesLoading) {
    return <PageTransition><div className="space-y-4"><Skeleton className="h-8 w-40" /><ChartSkeleton /><Skeleton className="h-32 w-full" /></div></PageTransition>
  }
  if (!isClubCompetition && !matches) {
    return <PageTransition><QueryState title="Spiele sind nicht verfügbar" message="Es liegen keine geladenen Spielinformationen vor." onRetry={() => { void retryMatches() }} /></PageTransition>
  }
  if (!match) {
    return (
      <PageTransition>
        <button type="button" onClick={backToGames} className="mb-2 min-h-11 text-sm font-semibold text-blue-a hover:underline">← Zurück zur Übersicht</button>
        <QueryState title="Spiel nicht gefunden" message="Dieses Spiel ist in der aktuellen Spielliste nicht enthalten. Kehre zur Übersicht zurück und wähle ein anderes Spiel." />
      </PageTransition>
    )
  }

  const analysisReady = !isClubCompetition || Boolean(analysisMatch)
  const missingAnalysisVersion = Boolean(needsClubAnalysis && coreMatch && !coreMatch.view_version && !analysisMatch)
  const analysisErrorMessage = missingAnalysisVersion
    ? 'Für diese Detaildaten fehlt die Versionsangabe. Lade die gespeicherten Spieldaten erneut.'
    : undefined
  const retryAnalysis = missingAnalysisVersion ? () => coreQuery.refetch() : () => analysisQuery.refetch()

  const kickoff = match.raw_match?.commence_time
  const hasKickoff = Boolean(kickoff && Number.isFinite(Date.parse(kickoff)))
  const kickoffLabel = hasKickoff ? `${shortDate(kickoff)} · ${kickoffTime(kickoff)}` : 'Anstoßzeit nicht verfügbar'
  const requestMatchesCurrentMatch = predict.variables?.targetCompetition === competition && predict.variables?.match.id === match.id
  const currentPrediction = requestMatchesCurrentMatch ? predict.data : undefined
  const fixtureState = fixtureStatus(match, now)
  const isUpcoming = fixtureState === 'upcoming'
  const archivedClubPrediction = isClubCompetition && !isUpcoming
    ? { ...(match.archived_prediction ?? {}), ...(archive.data?.[match.id]?.prediction ?? {}) }
    : undefined
  const clubPrediction: Prediction | undefined = isClubCompetition
    ? !isUpcoming ? archivedClubPrediction : currentPrediction ?? (view === 'model' && analysisMatch ? analysisMatch : match)
    : undefined
  const selectedPrediction = isClubCompetition ? clubPrediction : predict.data
  const clubCachePending = Boolean(isClubCompetition && isUpcoming && match.calculation_status === 'pending')
  const hasReadyClubPrediction = Boolean(currentPrediction && (
    currentPrediction.probabilities
    || (currentPrediction.model_tip && currentPrediction.model_tip !== 'N/A')
    || (currentPrediction.top_tip && currentPrediction.top_tip !== 'N/A')
  ))
  const clubCalculationPending = clubCachePending && !hasReadyClubPrediction
  const predictionIsPending = isClubCompetition ? isUpcoming && requestMatchesCurrentMatch && predict.isPending : predict.isPending
  const predictionHasError = isClubCompetition ? isUpcoming && requestMatchesCurrentMatch && predict.isError : predict.isError
  const predictionIsSuccess = isClubCompetition ? isUpcoming && requestMatchesCurrentMatch && predict.isSuccess : predict.isSuccess
  const canRetryPrediction = Boolean(predictionInput && (!isClubCompetition || isUpcoming))
  const cachedModelTip = isClubCompetition && !isUpcoming
    ? archivedClubPrediction?.model_tip ?? archivedClubPrediction?.top_tip ?? null
    : match.model_tip ?? match.top_tip
  const noArchivedForecast = Boolean(isClubCompetition && !isUpcoming && archive.data && !archive.error && (!cachedModelTip || cachedModelTip === 'N/A'))
  const predictionTip = selectedPrediction?.model_tip ?? selectedPrediction?.top_tip ?? null
  const modelTip = predictionTip ?? cachedModelTip
  const activeTip = modelTip && modelTip !== 'N/A' ? modelTip : null
  const canCopy = isUpcoming && Boolean(activeTip)
  const hasBookmakerOdds = Boolean(match.odds && [match.odds.home, match.odds.draw, match.odds.away].every((price) => Number.isFinite(price) && price > 1))
  const displayedPrediction = isClubCompetition
    ? clubPrediction
    : predict.data?.probabilities != null || predictionTip != null ? predict.data : match
  const displayedProbabilities = displayedPrediction?.probabilities ?? null
  const outcomeSource = outcomeSourceLabel(displayedPrediction?.source_mode, displayedPrediction?.source)
  const outcomeObservedAt = displayedPrediction?.observed_at ?? (displayedPrediction === match ? match.odds_observed_at : null)
  const marketProbabilities = hasBookmakerOdds ? computeImpliedProbs(match.odds) : null
  const tipInsights = rankedTipInsights(selectedPrediction?.xp_tips, selectedPrediction?.matrix)
  const recommendedInsight = tipInsights.find(item => item.tip === activeTip)
  const expectedPoints = predictionTip != null ? (recommendedInsight?.expectedPoints ?? selectedPrediction?.max_xp) : (isClubCompetition && !isUpcoming ? archivedClubPrediction?.max_xp : match.max_xp)
  const xgHome = isClubCompetition && !isUpcoming ? null : (selectedPrediction?.xg_home ?? match.xg_home)
  const xgAway = isClubCompetition && !isUpcoming ? null : (selectedPrediction?.xg_away ?? match.xg_away)
  const hintMatch: Match | undefined = displayedPrediction ? {
    ...match,
    calculation_status: undefined,
    probabilities: displayedPrediction.probabilities,
    source_mode: displayedPrediction.source_mode,
    source: displayedPrediction.source,
    observed_at: displayedPrediction.observed_at,
    input_provenance: displayedPrediction.input_provenance,
    provenance: displayedPrediction.provenance,
    home_form: isClubCompetition && !isUpcoming ? undefined : match.home_form,
    away_form: isClubCompetition && !isUpcoming ? undefined : match.away_form,
    xg_home: displayedPrediction.xg_home ?? (!isClubCompetition || isUpcoming ? match.xg_home : null),
    xg_away: displayedPrediction.xg_away ?? (!isClubCompetition || isUpcoming ? match.xg_away : null),
  } : undefined
  const missing = Object.entries(match.lineup_diff ?? {}).filter(([, value]) => value.missing?.length)
  const lineup = lineupState(match.match_intelligence, match.home_team, match.away_team)
  const stage = isPremierLeague ? 'Premier League' : stageLabel(match.stage)

  const copyTip = async () => {
    if (!activeTip) return
    try {
      await navigator.clipboard.writeText(activeTip)
      setCopyStatus('Der Modelltipp wurde in die Zwischenablage kopiert. Er wird dadurch nicht gespeichert.')
    } catch {
      setCopyStatus('Kopieren war nicht möglich. Du kannst den Modelltipp markieren und manuell kopieren.')
    }
  }

  return (
    <PageTransition>
      <div className="match-detail">
      <div className="detail-actions">
        <button type="button" onClick={backToGames} className="min-h-11 text-sm font-semibold text-blue-a hover:underline">← Zurück zur Übersicht</button>
        <button type="button" aria-label="Diese Teams vergleichen" onClick={() => { setSelectedTeams([match.home_team, match.away_team]); navigate('/team-form') }} className="min-h-11 text-xs font-semibold text-blue-a hover:underline">Teams vergleichen</button>
      </div>
      {isClubCompetition && coreMatch && coreQuery.error && <div className="mb-4 rounded-xl border border-amber-a/30 bg-amber-a/5 p-4 text-sm text-fg-2" role="alert">
        <p>Die gespeicherten Spieldaten konnten nicht aktualisiert werden. Der zuletzt verfügbare Stand bleibt sichtbar.</p>
        <button type="button" onClick={() => { void retryMatches() }} disabled={coreQuery.isFetching} className="mt-2 min-h-11 font-semibold text-blue-a underline disabled:opacity-50">Erneut versuchen</button>
      </div>}
      {isClubCompetition && coreMatch && !coreQuery.error && (coreQuery.processing || match.view_status === 'refreshing') && <div className="mb-4 rounded-xl border border-line bg-surface p-4 text-sm text-fg-2">
        <p role="status">Neue gespeicherte Daten werden übernommen. Der zuletzt veröffentlichte Stand und seine Quellenzeiten bleiben sichtbar.</p>
        <button type="button" onClick={() => { void retryMatches() }} disabled={coreQuery.isFetching} className="mt-2 min-h-11 font-semibold text-blue-a underline disabled:opacity-50">Erneut versuchen</button>
      </div>}
      {matchesError && <div className="mb-4"><QueryState title="Spiele konnten nicht aktualisiert werden" message="Die zuletzt geladenen Spielinformationen werden angezeigt. Prüfe die Verbindung und lade die Liste erneut." onRetry={() => { void retryMatches() }} /></div>}

      <header className="page-header match-heading">
        <p className="page-description">{stage}{match.is_ko_phase ? ' · K.-o.-Phase' : ''} · {kickoffLabel} · {matchStatusLabel(match, now)}</p>
        <h1 className="page-title mt-3 grid grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-2 text-xl tracking-tight sm:gap-5 sm:text-3xl">
          <span className="flex min-w-0 items-center gap-2"><TeamLogo name={match.home_team} src={match.home_logo} className="h-7 w-7 sm:h-9 sm:w-9" /><span className="min-w-0 break-words">{match.home_team}</span></span>
          <span className="text-xs font-medium text-fg-3 sm:text-sm">gegen</span>
          <span className="flex min-w-0 items-center justify-end gap-2 text-right"><span className="min-w-0 break-words">{match.away_team}</span><TeamLogo name={match.away_team} src={match.away_logo} className="h-7 w-7 sm:h-9 sm:w-9" /></span>
        </h1>
      </header>

      <ViewTabs id="match-analysis" label="Spielanalyse" items={MATCH_VIEWS} value={view} onChange={setView} wrap />

      <ViewPanel id="match-analysis" value="overview" active={view}>
        <div className="match-grid">
          <section className="match-card match-card-recommendation" aria-labelledby="recommendation-title">
            <div className="section-heading">
              <div>
                <p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Empfehlung</p>
                <h2 id="recommendation-title" className="mt-1 text-lg font-bold text-fg" aria-label="Empfohlener Ergebnistipp">Modelltipp</h2>
              </div>
              <MatchDataStatus match={match} prediction={predictionTip != null ? selectedPrediction : undefined} now={now} badge noArchivedForecast={noArchivedForecast} />
            </div>
            <div className="mt-3 flex items-center justify-between gap-4">
              <p className="display-num text-4xl text-fg">{activeTip ?? '–'}</p>
              <button type="button" onClick={() => { void copyTip() }} disabled={!canCopy} className="copy-tip-button max-w-44">Tipp kopieren <span aria-hidden="true">↗</span></button>
            </div>
            {copyStatus && <p role="status" className="mt-2 text-xs text-fg-2">{copyStatus}</p>}
            {clubCalculationPending && <p role="status" className="mt-3 text-xs text-fg-3">Analyse wird vorbereitet.</p>}
            {predictionIsPending && !clubCalculationPending && <p role="status" className="mt-3 text-xs text-fg-3">Die Spielanalyse wird aktualisiert. Der vorhandene Spieltipp bleibt sichtbar.</p>}
            {predictionHasError && <div className="mt-3 rounded-lg border border-line bg-surface-2 p-3 text-sm text-fg-2" role="alert">
              <p>Die Aktualisierung der Spielanalyse ist fehlgeschlagen{activeTip ? '; der vorhandene Spieltipp wird weiterhin angezeigt.' : '.'}</p>
              {canRetryPrediction && predictionInput && <button type="button" onClick={() => predict.mutate(predictionInput)} className="mt-2 min-h-11 font-semibold text-blue-a underline">Analyse erneut laden</button>}
            </div>}
            {predictionIsSuccess && !selectedPrediction?.model_tip && !selectedPrediction?.top_tip && !activeTip && <p className="mt-3 text-sm text-fg-2">Für dieses Spiel ist keine Ergebnismitteilung verfügbar.</p>}
          </section>

          <section className="match-card match-card-tip" aria-label="Dein Spieltipp">
            {archive.isLoading && <p role="status" className="rounded-lg border border-line p-4 text-sm text-fg-2">Meine gespeicherten Tipps werden geladen …</p>}
            {archive.error && <div role="alert" className="rounded-lg border border-line p-4 text-sm text-fg-2">
              <h2 className="font-semibold text-fg">Deine Tipps konnten nicht geladen werden</h2>
              <p className="mt-1">Lade die gespeicherten Tipps erneut, bevor du einen Tipp abgibst.</p>
              <button type="button" onClick={() => { void archive.refetch() }} disabled={archive.isFetching} className="mt-2 min-h-11 font-semibold text-blue-a underline disabled:opacity-50">Tipps erneut laden</button>
            </div>}
            {archive.data && <SharedTipEditor key={`${competition}:${match.id}`} match={match} competition={competition} savedTip={getSavedTipForMatch(match, archive.data)} now={now} unavailableReason={archive.error ? 'Tipps sind gerade nicht erreichbar. Deine Eingabe bleibt erhalten.' : undefined} />}
          </section>
        </div>

        <div className="match-grid analysis-section">
          <section className="surface-panel" aria-labelledby="outcome-title">
            <div className="section-heading">
              <div><h2 id="outcome-title" className="text-base font-bold text-fg">{isClubCompetition ? 'Sieg, Remis, Niederlage nach 90 Minuten' : 'Sieg, Remis, Niederlage'}</h2><p className="mt-1 text-xs text-fg-3">Einschätzung für den Spielausgang</p></div>
            </div>
            <OutcomeBar probabilities={displayedProbabilities} homeTeam={match.home_team} awayTeam={match.away_team} sourceLabel={outcomeSource} observedAt={outcomeObservedAt} compact basisLabel={isClubCompetition ? 'Nach 90 Minuten' : undefined} />
          </section>
          <MatchDataStatus match={match} prediction={predictionTip != null ? selectedPrediction : undefined} now={now} noArchivedForecast={noArchivedForecast} />
        </div>
      </ViewPanel>

      <ViewPanel id="match-analysis" value="form" active={view}>
        {isClubCompetition && !analysisReady && <ClubCoreSummary match={match} tip={activeTip} probabilities={displayedProbabilities} sourceLabel={outcomeSource} observedAt={outcomeObservedAt} />}
        {isClubCompetition && <ClubAnalysisLoadState loading={needsClubAnalysis && !analysisReady && analysisQuery.isLoading} processing={needsClubAnalysis ? analysisQuery.processing : undefined} error={needsClubAnalysis ? analysisQuery.error : undefined} errorMessage={needsClubAnalysis ? analysisErrorMessage : undefined} isFetching={analysisQuery.isFetching} onRetry={retryAnalysis} />}
        {analysisReady && <>
        <section className="analysis-section match-card" aria-labelledby="form-title">
          <div className="section-heading"><div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Teamleistung</p><h2 id="form-title" className="mt-1 text-lg font-bold text-fg">Tore & Form</h2></div></div>
          {xgHome != null && xgAway != null && xgHome + xgAway > 0 ? (
            <>
            <div className="detail-xg-grid" role="group" aria-label="Erwartete Tore laut Modell">
              {[
                { team: match.home_team, logo: match.home_logo, xg: xgHome, form: match.home_form },
                { team: match.away_team, logo: match.away_logo, xg: xgAway, form: match.away_form },
              ].map(({ team, logo, xg, form }) => (
                <div key={team} className="detail-xg-card" role="group" aria-label={`${team}: erwartete Tore ${xg.toFixed(2)}`}>
                  <div className="detail-xg-team"><TeamLogo name={team} src={logo} className="h-7 w-7" /><span>{team}</span></div>
                  <strong className="display-num detail-xg-value">{xg.toFixed(2)}</strong>
                  <span className="detail-xg-label">Erwartete Tore (Modell)</span>
                  {!isClubCompetition && <div className="mt-3" aria-label={`${team}: ${recentFormSummary(form)}`}><FormBadges form={form} /></div>}
                  {form?.status === 'stale' && <p className="mt-2 text-xs text-amber-a">Älterer Formstand</p>}
                  {form?.status === 'unavailable' && <p className="mt-2 text-xs text-fg-3">Formdaten nicht verfügbar.</p>}
                </div>
              ))}
            </div>
            <p className="text-xs text-fg-3">xG bezeichnet die erwarteten Tore aus der Modellprognose, nicht den tatsächlichen Torabschluss.</p>
            </>
          ) : <p className="mt-3 text-sm text-fg-2">Torprognose nicht verfügbar.</p>}
        </section>

        <section className="analysis-section match-card" aria-labelledby="history-title">
          <div className="section-heading"><div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Vergangene Spiele</p><h2 id="history-title" className="mt-1 text-lg font-bold text-fg">Letzte Pflichtspiele</h2></div></div>
          {!isClubCompetition && <p className="mt-2 text-xs text-fg-3">{match.home_form?.scope === 'league' || match.away_form?.scope === 'league' ? 'Die Form umfasst zuletzt erfasste Premier-League-Spiele, keine anderen Wettbewerbe.' : 'Die Form umfasst zuletzt erfasste Pflichtspiele aller Wettbewerbe.'}</p>}
          <div className="detail-team-forms" role="group" aria-label="Formvergleich der beiden Mannschaften">
            {[{ team: match.home_team, form: match.home_form }, { team: match.away_team, form: match.away_form }].map(({ team, form }) => (
              isClubCompetition
                ? <ClubTeamFormHistory key={team} team={team} form={form} beforeKickoff={kickoff ?? null} />
                : <section key={team} className="surface-panel">
                  <div className="flex items-center gap-2 text-sm font-bold text-fg"><TeamLogo name={team} />{team}</div>
                  <div className="mt-2"><FormBadges form={form} /></div>
                  <TeamFormHistory team={team} form={form} kickoff={kickoff} showHistoricalLineups={false} />
                </section>
            ))}
          </div>
        </section>
        </>}
      </ViewPanel>

      <ViewPanel id="match-analysis" value="lineups" active={view}>
        {isClubCompetition && !analysisReady && <ClubCoreSummary match={match} tip={activeTip} probabilities={displayedProbabilities} sourceLabel={outcomeSource} observedAt={outcomeObservedAt} />}
        {isClubCompetition && <ClubAnalysisLoadState loading={needsClubAnalysis && !analysisReady && analysisQuery.isLoading} processing={needsClubAnalysis ? analysisQuery.processing : undefined} error={needsClubAnalysis ? analysisQuery.error : undefined} errorMessage={needsClubAnalysis ? analysisErrorMessage : undefined} isFetching={analysisQuery.isFetching} onRetry={retryAnalysis} />}
        {analysisReady && <>
        {missing.length > 0 && <section className="analysis-section match-card" aria-labelledby="missing-title">
          <div className="section-heading"><div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-amber-a">Kaderhinweis</p><h2 id="missing-title" className="mt-1 text-lg font-bold text-fg">Fehlende Spieler in der Aufstellung</h2></div></div>
          {missing.map(([team, value]) => <p key={team} className="mt-2 text-sm text-fg-2"><b className="text-fg">{team}:</b> {value.missing.join(', ')}</p>)}
        </section>}

        <GlassCard className="analysis-section match-card match-card-lineup">
          <div className="section-heading">
            <div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Kurz vor Anpfiff</p><SectionTitle className="mt-1 text-lg">Aufstellungen & Spieler</SectionTitle></div>
            {lineup.kind === 'confirmed' && <span className="rounded-full bg-emerald-a/10 px-3 py-1 text-xs font-bold text-emerald-a">Bestätigt · {lineup.source === 'api_football' ? 'API-Football' : 'ESPN'}</span>}
          </div>
          {lineup.kind === 'confirmed' ? (
            <div className="mt-5 grid gap-7 lg:grid-cols-2">
              <TeamLineup team={match.home_team} lineup={lineup.home} />
              <TeamLineup team={match.away_team} lineup={lineup.away} />
            </div>
          ) : (
            <div className="mt-4 rounded-xl bg-surface-2 px-4 py-4">
              <p className="font-semibold text-fg">{lineup.message}</p>
              <p className="mt-1 text-sm leading-relaxed text-fg-2">{isPremierLeague ? 'Der Wartungslauf prüft ESPN etwa 35 und 15 Minuten vor dem Anpfiff, sofern Aufstellungen verfügbar sind. Diese Seite liest nur gespeicherte Daten.' : 'Wir prüfen automatisch etwa 35 und 15 Minuten vor dem Anpfiff. Bis dahin entstehen keine zusätzlichen API-Abfragen beim Öffnen dieser Seite.'}</p>
            </div>
          )}
          {isClubCompetition && (!match.match_intelligence?.injuries || match.match_intelligence.injuries.status !== 'fresh') && <p className="mt-4 text-xs text-fg-3">Keine verlässlichen Verletzungsdaten für dieses Spiel erfasst; daraus lässt sich nicht ableiten, ob Spieler fehlen.</p>}
          {missing.length === 0 && !isClubCompetition && <p className="mt-4 text-xs text-fg-3">Keine fehlenden Spieler für diese Aufstellung erfasst.</p>}
          {missing.length === 0 && isClubCompetition && lineup.kind === 'confirmed' && <p className="mt-4 text-xs text-fg-3">In den bestätigten Aufstellungen sind keine Spieler als fehlend markiert. Das ersetzt keine vollständigen Verletzungsdaten.</p>}
        </GlassCard>

        <section className="analysis-section match-card" aria-labelledby="historical-lineups-title">
          <div className="section-heading"><div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Archiv</p><h2 id="historical-lineups-title" className="mt-1 text-lg font-bold text-fg">Historische Aufstellungen</h2></div></div>
          <div className="match-grid mt-4">
            {[{ team: match.home_team, form: match.home_form }, { team: match.away_team, form: match.away_form }].map(({ team, form }) => {
              const history = (isClubCompetition ? verifiedClubFormMatches(form, { before: kickoff ?? null }) : form?.matches ?? []).slice(0, 10)
              return <section key={team} className="surface-panel"><h3 className="font-bold text-fg">{team}</h3>
                {history.length ? <ul className="mt-3 space-y-2">{history.map((item) => <HistoricalMatchRow key={item.fixture_id} item={item} />)}</ul> : <p className="mt-2 text-sm text-fg-2">Keine vergangenen Spiele für historische Aufstellungen verfügbar.</p>}
              </section>
            })}
          </div>
        </section>
        </>}
      </ViewPanel>

      <ViewPanel id="match-analysis" value="market" active={view}>
        <section className="analysis-section match-card" aria-labelledby="market-title">
          <div className="section-heading"><div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Buchmacher</p><h2 id="market-title" className="mt-1 text-lg font-bold text-fg">Aktuelle Quoten</h2></div></div>
          {hasBookmakerOdds && marketProbabilities ? <>
            <p className="mt-2 text-sm text-fg-2">Dezimalquoten für Heimsieg, Remis und Auswärtssieg. Die danebenstehenden Chancen werden aus diesen drei Quoten normalisiert und sind keine Modellprognose.</p>
            <p className="mt-2 text-xs text-fg-3">Quelle: {match.odds_provenance?.source === 'odds_api' ? 'The Odds API' : String(match.odds_provenance?.source ?? 'Quelle nicht belegt')} · {match.odds_observed_at ? formatObservedAt(match.odds_observed_at) : 'Zeitpunkt nicht verfügbar'}</p>
            <div className="market-outcomes mt-4" role="list" aria-label="Buchmacherchancen für Heimsieg, Remis und Auswärtssieg">
              {[
                { key: 'home', label: `Heimsieg · ${match.home_team}` },
                { key: 'draw', label: 'Unentschieden' },
                { key: 'away', label: `Auswärtssieg · ${match.away_team}` },
              ].map(({ key, label }) => {
                const price = match.odds?.[key as 'home' | 'draw' | 'away']
                const probability = marketProbabilities[key as 'home' | 'draw' | 'away']
                return <div key={key} className="market-outcome" role="listitem">
                  <span className="market-outcome-label">{label}</span>
                  <span className="market-outcome-values"><b className="tabular-nums text-fg">{price?.toFixed(2) ?? '–'}</b><span className="text-xs text-fg-3">{pct(probability)} implizit</span></span>
                </div>
              })}
            </div>
          </> : <p className="mt-3 rounded-lg bg-surface-2 p-4 text-sm text-fg-2">Für dieses Spiel sind keine aktuellen Buchmacherquoten verfügbar.</p>}
        </section>

        <details className="analysis-section match-card rounded-2xl border border-line bg-surface px-5 py-4" onToggle={(event) => setShowOddsHistory(event.currentTarget.open)}>
          <summary className="min-h-11 cursor-pointer text-sm font-bold text-fg">Wie haben sich die Quoten verändert?</summary>
          <OddsHistory matchId={match.id} homeTeam={match.home_team} awayTeam={match.away_team} enabled={showOddsHistory} />
        </details>
      </ViewPanel>

      <ViewPanel id="match-analysis" value="model" active={view}>
        {isClubCompetition && !analysisReady && <ClubCoreSummary match={match} tip={activeTip} probabilities={displayedProbabilities} sourceLabel={outcomeSource} observedAt={outcomeObservedAt} />}
        {isClubCompetition && <ClubAnalysisLoadState loading={needsClubAnalysis && !analysisReady && analysisQuery.isLoading} processing={needsClubAnalysis ? analysisQuery.processing : undefined} error={needsClubAnalysis ? analysisQuery.error : undefined} errorMessage={needsClubAnalysis ? analysisErrorMessage : undefined} isFetching={analysisQuery.isFetching} onRetry={retryAnalysis} />}
        {analysisReady && <>
        <section className="analysis-section match-card" aria-labelledby="model-title">
          <div className="section-heading"><div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Ergebnismodell</p><h2 id="model-title" className="mt-1 text-lg font-bold text-fg">Ergebnis-Alternativen</h2></div></div>
          <p className="mt-2 text-xs text-fg-3">Nach erwarteten Tippspielpunkten. Die Chance für den exakten Treffer ist davon getrennt.</p>
          {activeTip && <div className="metric-strip mt-4">
            <div className="surface-panel"><span className="block text-xs text-fg-3">Modelltipp</span><strong className="mt-1 block display-num text-2xl text-fg">{activeTip}</strong></div>
            <div className="surface-panel"><span className="block text-xs text-fg-3">Ø erwartete Punkte</span><strong className="mt-1 block display-num text-2xl text-fg">{expectedPoints != null && Number.isFinite(expectedPoints) ? expectedPoints.toFixed(2) : '–'}</strong></div>
            <div className="surface-panel"><span className="block text-xs text-fg-3">Exakte Trefferchance</span><strong className="mt-1 block display-num text-2xl text-fg">{recommendedInsight?.exactChance != null ? pct(recommendedInsight.exactChance) : '–'}</strong></div>
          </div>}
          {tipInsights.length ? <ol className="ranking-list mt-4">{tipInsights.map((item, index) => (
            <li key={item.tip} className="ranking-row"><span className="flex items-center gap-3"><b className="display-num text-xl text-fg">{item.tip}</b>{index === 0 && <span className="rounded-full bg-blue-a/10 px-2 py-1 text-xs font-medium text-blue-a">Empfehlung</span>}</span><span className="text-right"><b className="block tabular-nums text-fg">{item.expectedPoints.toFixed(2)} Punkte</b><span className="text-xs tabular-nums text-fg-3">{item.exactChance === null ? 'Trefferchance nicht verfügbar' : `${(item.exactChance * 100).toFixed(1)} % genau`}</span></span></li>
          ))}</ol> : <p className="mt-4 text-sm text-fg-2">{predictionHasError ? 'Die Ergebnistipps konnten nicht berechnet werden.' : predictionIsPending ? 'Die Ergebnistipps werden berechnet.' : 'Für dieses Spiel liegen keine weiteren Ergebnistipps vor.'}</p>}
        </section>

        <div className="match-grid analysis-section">
          <section className="match-card" aria-labelledby="matrix-title"><div className="section-heading"><div><h2 id="matrix-title" className="text-base font-bold text-fg">Wahrscheinlichkeit je Ergebnis</h2><p className="mt-1 text-xs text-fg-3">{isClubCompetition ? 'Heimtore (Zeilen) · Auswärtstore (Spalten)' : 'Einzelne Spielstände laut Score-Matrix'}</p></div></div><div className="mt-4">{selectedPrediction?.matrix ? <ScoreHeatmap modelTip={activeTip} calc={selectedPrediction} homeDisp={match.home_disp || match.home_team} awayDisp={match.away_disp || match.away_team} /> : <p className="text-sm text-fg-2">Für die Ergebnistabelle sind keine Daten verfügbar.</p>}</div></section>
          <section className="match-card" aria-labelledby="other-tips-title"><div className="section-heading"><div><h2 id="other-tips-title" className="text-base font-bold text-fg">Weitere Modelltipps</h2><p className="mt-1 text-xs text-fg-3">Alternative Vorschläge nach erwarteten Punkten</p></div></div>
            {selectedPrediction?.xp_tips?.length ? <ol className="ranking-list mt-3">{selectedPrediction.xp_tips.slice(0, 5).map((item, index) => <li key={item.Tipp} className="ranking-row"><span className="text-fg-2">{index + 1}. <b className="ml-1 display-num text-lg text-fg">{item.Tipp}</b></span><span className="tabular-nums text-fg-2">{item.xP.toFixed(2)} erwartete Punkte</span></li>)}</ol> : <p className="mt-3 text-sm text-fg-2">Keine weiteren Modelltipps verfügbar.</p>}
          </section>
          {(!isClubCompetition || (isUpcoming && !clubCachePending)) && match.bots && Object.keys(match.bots).length > 0 && <section className="match-card"><div className="section-heading"><h2 className="text-base font-bold text-fg">Bot-Vorschläge</h2></div><ul className="ranking-list mt-3">{(Object.keys(BOT_LABELS) as BotKey[]).map((key) => {
            const tip = match.bots?.[key]?.tip
            return tip ? <li key={key} className="ranking-row"><span className="text-fg-2">{BOT_LABELS[key]}</span><b className="display-num text-fg">{tip}</b></li> : null
          })}</ul></section>}
        </div>

        <section className="analysis-section match-card"><div className="section-heading"><div><p className="text-xs font-semibold uppercase tracking-[0.14em] text-accent">Zusätzlicher Kontext</p><h2 className="mt-1 text-lg font-bold text-fg">Spielhinweise</h2></div></div><div className="mt-3"><MatchHintCard match={clubCalculationPending ? { ...match, calculation_status: 'pending' } : hintMatch} basis="model" competition={competition} /></div></section>

        <details className="analysis-section match-card info-disclosure">
          <summary>Wie wird der Tipp gewählt?</summary>
          <div className="info-content"><p>Das Modell wählt den Ergebnistipp mit den höchsten erwarteten Tippspielpunkten. Erwartete Punkte sind der Durchschnitt über mögliche Ergebnisse. Torwerte beschreiben einen Modellschnitt und sind kein garantiertes Ergebnis.</p><p className="mt-2">Kopieren überträgt den Vorschlag nur in die Zwischenablage. Speichern legt deinen Tipp im App-Archiv ab, damit du deine Ergebnisse mit dem Modell und den Bots vergleichen kannst. Die Abgabe schließt fünf Minuten vor Anpfiff.</p></div>
        </details>
        </>}
      </ViewPanel>
      </div>
    </PageTransition>
  )
}
