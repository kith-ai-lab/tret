import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type DragEvent, type KeyboardEvent, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'

import {
  api,
  autoApproveApi,
  ApiError,
  type ChatAttachment,
  type ChatMessage,
  type ConversationDetail,
  type SessionFolder,
  type Harness,
  type ModelInfo,
  type ModelPolicy,
  objectiveDescription,
  ROUTING_OBJECTIVES,
} from '../api/client'
import { useRunStream } from '../api/useRunStream'
import { BatchCards } from '../components/chat/BatchCard'
import { ChecksBar, SavedFileChips } from '../components/chat/ChecksBar'
import { DraftedFiles } from '../components/chat/DraftedFiles'
import { type DisplayTurn, joinedContent, saveableBlocks, threadItems } from '../components/chat/deliverables'
import { FolderChooserProvider, SaveAll } from '../components/chat/SaveToFolder'
import { createSendLock, runExclusive, shouldFlushQueue } from '../components/chat/sendLock'
import '../components/chat/chat-thread.css'
import { DelegatedWork, DelegatedWorkDisclosure } from '../components/chat/DelegatedWork'
import { DocumentPaneLayout } from '../components/chat/documentPaneContext'
import { ModelLabel, PriorityMenu } from '../components/chat/PriorityMenu'
import { SessionPanel } from '../components/chat/SessionPanel'
import { SessionRail } from '../components/chat/SessionRail'
import { formatCredits, formatGrams } from '../components/chat/sessionTotals'
import { modelDisplayName } from '../components/chat/modelNames'
import { liveSteps, toolLabel } from '../components/chat/toolLabels'
import { defaultSessionFolders } from '../components/chat/defaultFolders'
import {
  ComposerPlusMenu,
  FolderChips,
  FolderPickerModal,
  mergeFolders,
  toRef,
} from '../components/chat/SessionFolders'
import { TurnResults } from '../components/chat/ResultCard'
import { EnergyDetail } from '../components/shared/EnergyDetail'
import { WaterPanel } from '../components/shared/WaterFootprint'
import { MethodV3Line } from '../components/shared/MethodV3Line'
import {
  BAND_SHORT,
  MONEY_PCT_PRECISION_NOTE,
  avoidedFraming,
  avoidedMoneyFraming,
  coarseComparison,
  moneyPctCompact,
} from '../components/shared/emissions'
import {
  formatCo2eWithBand,
  formatCost,
  formatCostSigned,
  formatTokens,
} from '../components/shared/format'
import { SAVE_PENDING_EVENT, UNCONDITIONAL_STEPS, hasPendingSave, nextAutosaveCheck } from '../components/chat/autosavePoll'
import { LiveFootprint } from '../components/shared/LiveFootprint'
import { MarkdownDoc } from '../components/shared/MarkdownDoc'
import { RoutingBadge, shortModelName } from '../components/shared/RoutingBadge'
import { type ChatWording, chatWording, useCanOpen, useEdition } from '../edition'
import { ModelSelect, overrideWarning } from './Workbench'

// localStorage keys for the composer's per-turn overrides. Both persist across
// reloads for the session; either can be cleared back to "harness default" by
// picking the empty option.
const OBJECTIVE_STORAGE_KEY = 'tret.chat.objective'
const MODEL_OVERRIDE_STORAGE_KEY = 'tret.chat.modelOverride'
// Which harness a *new* chat will use. Empty means "default" — the backend's
// own chat harness (the first non-archived task_profile == 'chat' harness).
// Fixed per conversation once one exists (see `harness_id` on the
// conversation itself), so this key only ever governs the next new chat.
const HARNESS_STORAGE_KEY = 'tret.chat.harness'

// Tools whose activity pill is evidence of delegated child runs — a completed
// turn with one of these gets the "Delegated work" disclosure alongside its
// pills, since the pill summary alone ("delegated 3 tasks in parallel: a, b")
// is not the only record of what ran.
const DELEGATION_TOOLS = new Set(['run_harness_task', 'delegate_parallel', 'spawn_subagent'])

/** R01: what the Continue button sends after a cut-off reply. */
const CONTINUE_PROMPT = 'Continue exactly where you stopped. Do not repeat what you already wrote.'
const CONTINUE_STEPS_PROMPT = 'Continue from where you stopped and finish the task.'

const EXAMPLE_PROMPTS = [
  {
    title: 'Trust a vendor score',
    prompt: 'Is the vendor flood score for Alder Point (S-003) still trustworthy?',
  },
  {
    title: 'Extract evidence',
    prompt: 'Extract governance evidence from the uploaded questionnaire',
  },
  { title: 'Survey the data', prompt: 'What datasets do we have?' },
  {
    title: 'Draft a section',
    prompt: 'Draft the risk management section of the TCFD assessment',
  },
]

/** `active_run_id` from a 409 "reply still in progress" refusal, else null. */
const SUMMARY_PANEL_STORAGE_KEY = 'tret.chat.summaryPanel'

function activeRunIdOf409(error: unknown): string | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const body = error.body as { active_run_id?: unknown } | undefined
  return typeof body?.active_run_id === 'string' ? body.active_run_id : null
}

/** A file chip in the composer: uploaded to /documents as soon as it is picked,
 *  then referenced by id when the message is sent. */
type Attachment = {
  key: string
  filename: string
  size: number
  status: 'uploading' | 'done' | 'error'
  docId?: string
  error?: string
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

/** Why a send must wait (null when attachments allow it). */
function attachmentBlockReason(attachments: Attachment[]): string | null {
  if (attachments.some((a) => a.status === 'uploading')) return 'Wait for uploads to finish'
  if (attachments.some((a) => a.status === 'error')) return 'Remove failed attachments first'
  return null
}

interface PendingTurn {
  conversationId: string
  runId: string
}

type SendSource = 'composer' | 'queued' | 'continue' | 'continue_steps'
/** A Continue button send: no attachments, and the text did not come from the composer. */
const isContinueSource = (source?: SendSource) => source === 'continue' || source === 'continue_steps'

export function Chat() {
  const queryClient = useQueryClient()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [pending, setPending] = useState<PendingTurn | null>(null)
  const [draft, setDraft] = useState('')
  const [railOpen, setRailOpen] = useState(true)
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const attachmentSeq = useRef(0)
  const wording = chatWording(useEdition())
  // Folders picked on the landing screen, before a conversation exists. They
  // ride along on the create-conversation request at first send.
  const [landingOverride, setLandingOverride] = useState<SessionFolder[] | null>(null)
  const [createError, setCreateError] = useState<string | null>(null)
  // R15: taken synchronously at the top of `send`, released when the request
  // settles. React state alone cannot stop two Enters in one tick.
  const sendLock = useRef(createSendLock()).current
  // R16: the one message typed while a reply is running; sent when it ends.
  const [queued, setQueued] = useState<string | null>(null)

  const conversationsQuery = useQuery({
    queryKey: ['conversations'],
    queryFn: api.listConversations,
  })
  const conversations = conversationsQuery.data ?? []
  const modelsQuery = useQuery({ queryKey: ['models'], queryFn: api.listModels })
  // Same ['me'] query App.tsx already keeps warm (staleTime: Infinity), read
  // here only to notice a workspace switch — see the reset effect below.
  const meQuery = useQuery({ queryKey: ['me'], queryFn: api.me, staleTime: Infinity })
  const workspaceId = meQuery.data?.current_workspace_id ?? null
  // The landing screen shows the folders a new session would inherit (the
  // user's last session's) as removable chips, until the user edits the list.
  // The create call then always sends the list explicitly.
  const landingFolders = useMemo(
    () => landingOverride ?? defaultSessionFolders(conversationsQuery.data ?? [], meQuery.data?.id),
    [landingOverride, conversationsQuery.data, meQuery.data?.id],
  )
  // When every category is approved automatically nothing waits in Approvals,
  // so the "responses are drafts" hint would be wrong. Fails open: while loading
  // or on error the hint stays.
  const autoApproveQuery = useQuery({
    queryKey: ['auto-approve'],
    queryFn: autoApproveApi.get,
    staleTime: 60_000,
  })
  const allAutoApproved = (autoApproveQuery.data?.effective.length ?? 0) >= 3
  // Read for the composer's model picker only: a per-turn `model_override` is
  // confined to the chat harness's own policy (router.py's
  // `_assert_override_within_policy`), so the picker has to know that policy or
  // it will happily offer a model the run is going to be refused for.
  const harnessesQuery = useQuery({ queryKey: ['harnesses'], queryFn: api.listHarnesses })

  // Per-turn routing overrides for the composer. Empty string means "use the
  // harness's configured default" — that default is never silently guessed
  // here, and an override is only sent when the user actually picked one.
  // Persisted per browser (not per conversation): the choice carries forward
  // to the next message and the next chat, same as leaving a filter set.
  const [storedObjective, setObjective] = useState<string>(
    () => localStorage.getItem(OBJECTIVE_STORAGE_KEY) ?? '',
  )
  const [storedModelOverride, setModelOverride] = useState<string>(
    () => localStorage.getItem(MODEL_OVERRIDE_STORAGE_KEY) ?? '',
  )
  useEffect(() => localStorage.setItem(OBJECTIVE_STORAGE_KEY, storedObjective), [storedObjective])
  useEffect(
    () => localStorage.setItem(MODEL_OVERRIDE_STORAGE_KEY, storedModelOverride),
    [storedModelOverride],
  )
  // The cohort edition hides the model override and harness pickers (members
  // get the default routing), so a value saved from an earlier standard-edition
  // session must not still be sent. It is ignored here, not deleted: the stored
  // value (above) comes back untouched if the workspace returns to the standard
  // edition. The objective is different (R27): cohort shows it as a plain
  // "Priority" control backed by the same stored value.
  const cohort = useEdition() === 'cohort'
  const objective = storedObjective
  const modelOverride = cohort ? '' : storedModelOverride

  // Which harness the *next new* chat will start on. Empty means "default".
  // Persisted the same way as the two overrides above, but it only ever
  // applies before a conversation exists — once one does, its harness is
  // fixed and this selection is irrelevant to it.
  const [storedHarnessId, setSelectedHarnessId] = useState<string>(
    () => localStorage.getItem(HARNESS_STORAGE_KEY) ?? '',
  )
  useEffect(() => localStorage.setItem(HARNESS_STORAGE_KEY, storedHarnessId), [storedHarnessId])
  const selectedHarnessId = cohort ? '' : storedHarnessId
  // A stored id from a harness that has since been archived or deleted falls
  // back to "default" rather than silently sending a dangling id.
  useEffect(() => {
    if (harnessesQuery.data === undefined) return
    if (storedHarnessId && !harnessesQuery.data.some((h) => h.id === storedHarnessId)) {
      setSelectedHarnessId('')
    }
  }, [harnessesQuery.data, storedHarnessId])

  // Default to the most recent conversation once the list first loads. Never
  // override the user's explicit selection (incl. the deliberate null of a
  // fresh chat).
  // `?session=<id>` (or `new`) on arrival asks for a particular session
  // instead: the "+" menu's Microsoft sign-in returns that way. Read once and
  // removed from the URL; an id that is not in the list falls back to the
  // most recent.
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedSessionRef = useRef<string | null>(searchParams.get('session'))
  const initializedRef = useRef(false)
  useEffect(() => {
    if (conversationsQuery.data === undefined || initializedRef.current) return
    initializedRef.current = true
    const requested = requestedSessionRef.current
    requestedSessionRef.current = null
    const fallback = conversationsQuery.data[0]?.id ?? null
    if (requested === 'new') {
      setSelectedId(null)
    } else if (requested && conversationsQuery.data.some((c) => c.id === requested)) {
      setSelectedId(requested)
    } else if (requested) {
      // Not in the default (unarchived, newest 100) list: an archived or older
      // session a link points at. Open it directly; only a 404 falls back.
      setSelectedId(fallback)
      api
        .getConversation(requested)
        .then((conv) => {
          queryClient.setQueryData(['conversation', conv.id], conv)
          // Only if the user has not picked something else meanwhile.
          setSelectedId((cur) => (cur === fallback || cur === null ? conv.id : cur))
        })
        .catch(() => undefined)
    } else {
      setSelectedId(fallback)
    }
    if (requested !== null) setSearchParams({}, { replace: true })
    // setSearchParams changes identity on every navigation; this runs once per
    // workspace, like the default pick it extends.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationsQuery.data])

  // `selectedId` and the "already defaulted" flag above are per-workspace:
  // App.tsx's workspace switcher clears every query cache but never touches
  // this view's local state, so without this the picker keeps pointing at a
  // conversation id from the workspace just left, and the thread renders
  // "Conversation not found" instead of the new workspace's most recent chat.
  // `undefined` means "haven't learned the workspace yet" — that first
  // resolution just records a baseline (it must not clobber the selection the
  // effect above already made from the initial conversation list); only an
  // actual change away from a known workspace resets state, re-arming the
  // effect above to re-pick a default for the new workspace.
  const workspaceRef = useRef<string | null | undefined>(undefined)
  useEffect(() => {
    if (workspaceRef.current !== undefined && workspaceRef.current !== workspaceId) {
      setSelectedId(null)
      setPending(null)
      setQueued(null)
      // Chips hold document ids of the old workspace; sending them to the new
      // one would 404.
      setAttachments([])
      initializedRef.current = false
    }
    workspaceRef.current = workspaceId
  }, [workspaceId])

  const conversationQuery = useQuery({
    queryKey: ['conversation', selectedId],
    queryFn: () => api.getConversation(selectedId!),
    enabled: !!selectedId,
  })

  const stream = useRunStream(pending?.runId ?? null)

  // Cohort "Session summary" panel: open/closed is remembered per browser.
  const [summaryOpen, setSummaryOpen] = useState<boolean>(() => {
    try {
      return localStorage.getItem(SUMMARY_PANEL_STORAGE_KEY) === '1'
    } catch {
      return false
    }
  })
  const toggleSummary = () =>
    setSummaryOpen((open) => {
      try {
        localStorage.setItem(SUMMARY_PANEL_STORAGE_KEY, open ? '0' : '1')
      } catch {
        // storage blocked: the panel still toggles for this visit
      }
      return !open
    })
  // Set the moment a turn's reply lands (cohort); drives the late refetches below.
  // `step` is where the check schedule starts (0 = after a turn; 2 = a save is still uploading).
  const [settled, setSettled] = useState<{ conversationId: string; step: number } | null>(null)

  // While a turn is in flight, poll the conversation until the assistant
  // message for that run is appended server-side. Manual interval (not
  // refetchInterval) so polling continues even in unfocused/background tabs.
  useEffect(() => {
    if (!pending) return
    const timer = window.setInterval(() => {
      void queryClient.invalidateQueries({ queryKey: ['conversation', pending.conversationId] })
    }, 1500)
    return () => window.clearInterval(timer)
  }, [pending, queryClient])

  // When the persisted assistant message lands, close out the live turn.
  useEffect(() => {
    if (!pending || conversationQuery.data?.id !== pending.conversationId) return
    const landed = conversationQuery.data.messages.some(
      (m) => m.role === 'assistant' && m.run_id === pending.runId,
    )
    if (landed) {
      setPending(null)
      if (cohort) setSettled({ conversationId: pending.conversationId, step: 0 })
      queryClient.invalidateQueries({ queryKey: ['conversations'] })
      queryClient.invalidateQueries({ queryKey: ['runs'] })
    }
  }, [conversationQuery.data, pending, queryClient, cohort])

  // Cohort autosave runs on the server just after a turn ends, so its saved-file
  // chips only appear on a later refetch: look again ~4 s and ~12 s after the
  // reply landed, then every 10 s while a save is still pending (see
  // autosavePoll.ts), for 2 minutes at most. Timers are cancelled on unmount or
  // when the session changes.
  useEffect(() => {
    if (!settled || settled.conversationId !== selectedId) return
    const key = ['conversation', settled.conversationId]
    let cancelled = false
    let timer: number | undefined
    let step = settled.step
    let elapsedMs = 0
    const schedule = (hasPending: boolean) => {
      const delay = nextAutosaveCheck({ step, elapsedMs, hasPending })
      if (delay === null) return
      timer = window.setTimeout(async () => {
        await queryClient.invalidateQueries({ queryKey: key })
        if (cancelled) return
        step += 1
        elapsedMs += delay
        schedule(hasPendingSave(queryClient.getQueryData<ConversationDetail>(key)))
      }, delay)
    }
    schedule(true)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [settled, selectedId, queryClient])

  // A save answered "still saving" asks for the checks to start again.
  useEffect(() => {
    const onPending = (e: Event) => {
      const id = (e as CustomEvent<string>).detail
      if (id) setSettled({ conversationId: id, step: UNCONDITIONAL_STEPS })
    }
    window.addEventListener(SAVE_PENDING_EVENT, onPending)
    return () => window.removeEventListener(SAVE_PENDING_EVENT, onPending)
  }, [])

  // Resume after a reload (or after returning to a conversation whose reply is
  // still being generated): the server reports its live run, so re-subscribe.
  // The event stream replays its backlog on connect, which rebuilds the
  // partial reply, and the poll above picks the final message up as usual.
  const serverActiveRunId =
    selectedId && conversationQuery.data?.id === selectedId
      ? (conversationQuery.data.active_run_id ?? null)
      : null
  const serverRunAlreadyLanded =
    !!serverActiveRunId &&
    !!conversationQuery.data?.messages.some(
      (m) => m.role === 'assistant' && m.run_id === serverActiveRunId,
    )
  useEffect(() => {
    if (pending || !selectedId || !serverActiveRunId || serverRunAlreadyLanded) return
    setPending({ conversationId: selectedId, runId: serverActiveRunId })
  }, [pending, selectedId, serverActiveRunId, serverRunAlreadyLanded])

  const startNewChat = useCallback(() => {
    setPending(null)
    setQueued(null)
    setDraft('')
    setAttachments([])
    setLandingOverride(null)
    setCreateError(null)
    setSelectedId(null)
  }, [])

  // Each file uploads immediately. Completion handlers map over the current
  // list by key, so a chip removed (or cleared by a send) mid-upload is simply
  // not found and the late result is dropped.
  const addFiles = useCallback(
    (files: File[]) => {
      for (const file of files) {
        const key = `att-${(attachmentSeq.current += 1)}`
        setAttachments((prev) => [
          ...prev,
          { key, filename: file.name, size: file.size, status: 'uploading' },
        ])
        api
          .uploadDocument(file)
          .then((doc) => {
            setAttachments((prev) =>
              prev.map((a) => (a.key === key ? { ...a, status: 'done', docId: doc.id } : a)),
            )
            queryClient.invalidateQueries({ queryKey: ['documents'] })
          })
          .catch((err: unknown) => {
            const message = err instanceof Error ? err.message : 'Upload failed'
            setAttachments((prev) =>
              prev.map((a) => (a.key === key ? { ...a, status: 'error', error: message } : a)),
            )
          })
      }
    },
    [queryClient],
  )
  const removeAttachment = useCallback((key: string) => {
    setAttachments((prev) => prev.filter((a) => a.key !== key))
  }, [])

  // Thread folders: every change PUTs the full new list; the response is the
  // whole conversation, which replaces the cached one.
  const foldersMutation = useMutation({
    mutationFn: ({ id, folders }: { id: string; folders: SessionFolder[] }) =>
      api.setConversationFolders(id, folders.map(toRef)),
    onSuccess: (data, { id }) => {
      queryClient.setQueryData(['conversation', id], (prev: ConversationDetail | undefined) =>
        prev ? { ...prev, ...data } : data,
      )
      queryClient.invalidateQueries({ queryKey: ['conversations'] })
      // Save buttons already on screen read this: a folder attached (or removed)
      // now changes where they can save, with no reload.
      queryClient.invalidateQueries({ queryKey: ['write-targets', id] })
    },
  })
  useEffect(() => {
    setCreateError(null)
  }, [selectedId])
  const { reset: resetFolders } = foldersMutation
  useEffect(() => {
    resetFolders()
  }, [selectedId, resetFolders])

  const sendMutation = useMutation({
    mutationFn: ({
      conversationId,
      text,
      documentIds,
      source,
    }: {
      conversationId: string
      text: string
      documentIds: string[]
      source?: SendSource
    }) =>
      api.sendChatMessage(conversationId, text, {
        model_override: modelOverride || undefined,
        objective: objective || undefined,
        document_ids: documentIds,
        // The Continue button: the reply is the rest of the cut-off one.
        continuation: source === 'continue',
        // The step-limit Continue: same task, tools kept.
        continue_steps: source === 'continue_steps',
      }),
    onSuccess: (data, { documentIds }) => {
      // Only the chips this send carried: a file attached while the landing
      // screen was still creating the conversation stays for the next turn.
      setAttachments((prev) => prev.filter((a) => !(a.docId && documentIds.includes(a.docId))))
      setPending({ conversationId: data.conversation_id, runId: data.run_id })
      queryClient.invalidateQueries({ queryKey: ['conversation', data.conversation_id] })
      queryClient.invalidateQueries({ queryKey: ['conversations'] })
    },
    onError: (error, { conversationId, text, source }) => {
      // 409: a reply is already being generated (another tab, or a send that
      // raced a reload). Nothing was sent, so follow the live run instead of
      // erroring and hand the unsent text back to the composer.
      // Any other error (e.g. 404 for an attachment deleted since upload)
      // keeps the text and chips too, so nothing typed is lost.
      const activeRunId = activeRunIdOf409(error)
      // A queued message that fails goes back to the queue slot, not the composer
      // (which may hold newer typing); a failed Continue just shows the error.
      if (source === 'queued') setQueued((q) => q ?? text)
      else if (!isContinueSource(source)) setDraft((d) => d || text)
      if (activeRunId) {
        setPending({ conversationId, runId: activeRunId })
        queryClient.invalidateQueries({ queryKey: ['conversation', conversationId] })
      }
    },
  })

  // Stop the in-flight reply. The run is cancelled server-side and still
  // appends its assistant message ("(run cancelled: …)"), so the existing poll
  // closes the turn out; the button stays disabled until that happens.
  const cancelMutation = useMutation({ mutationFn: (runId: string) => api.cancelRun(runId) })
  const { reset: resetCancel } = cancelMutation
  const pendingRunId = pending?.runId ?? null
  useEffect(() => {
    resetCancel()
  }, [pendingRunId, resetCancel])
  const stopping = cancelMutation.isPending || cancelMutation.isSuccess
  const sendError = createError
    ? createError
    : sendMutation.isError && !activeRunIdOf409(sendMutation.error)
      ? (sendMutation.error as Error).message
      : cancelMutation.isError
        ? `Could not stop the reply — ${(cancelMutation.error as Error).message}`
        : null

  const inFlight = pending !== null || sendMutation.isPending

  const conversationNow = selectedId ? conversationQuery.data : undefined
  const folderList: SessionFolder[] = selectedId ? (conversationNow?.folders ?? []) : landingFolders
  // A thread whose conversation has not loaded yet has no list to edit.
  const folderBusy = foldersMutation.isPending || (!!selectedId && !conversationNow)
  const addFolders = (picked: SessionFolder[]) => {
    if (!selectedId) {
      setLandingOverride(mergeFolders(landingFolders, picked))
      return
    }
    foldersMutation.mutate({ id: selectedId, folders: mergeFolders(folderList, picked) })
  }
  const removeFolder = (folder: SessionFolder) => {
    const next = folderList.filter((f) => !(f.drive_id === folder.drive_id && f.item_id === folder.item_id))
    if (!selectedId) setLandingOverride(next)
    else foldersMutation.mutate({ id: selectedId, folders: next })
  }
  // "Choose folder…" on a Save button: the same picker as the composer's "+"
  // menu, attaching the pick to this session through the same mutation.
  const [savePickerOpen, setSavePickerOpen] = useState(false)
  const openSavePicker = useCallback(() => setSavePickerOpen(true), [])
  const folderProps = {
    folders: folderList,
    folderBusy,
    folderError: selectedId ? (foldersMutation.error as Error | null) : null,
    onAddFolders: addFolders,
    onRemoveFolder: removeFolder,
    // Where "Connect OneDrive…" in the "+" menu comes back to after the
    // Microsoft sign-in: this session, or a fresh landing (read by the
    // `?session=` handling below). The open session is not otherwise in the URL.
    connectReturnTo: `/?session=${selectedId ? encodeURIComponent(selectedId) : 'new'}`,
  }

  const send = useCallback(
    // `source`: 'queued' or 'continue' means the text did not come from the composer (the auto-sent
    // queued message, the continue prompt), so whatever is in the composer now
    // was typed afterwards and must survive.
    async (text: string, source: SendSource = 'composer') => {
      const trimmed = text.trim()
      // A Continue carries no attachments, so an unfinished upload does not block it.
      if (!trimmed || (!isContinueSource(source) && attachmentBlockReason(attachments))) return
      // R15: a second Enter while a send is still being set up (including the
      // new-session create) is ignored outright — never a second session.
      if (sendLock.held) return
      // R16: a reply is running. Keep ONE message to send when it finishes.
      if (inFlight) {
        if (queued === null) {
          setQueued(trimmed)
          setDraft('')
        }
        return
      }
      await runExclusive(sendLock, async () => {
        // Continue finishes the previous reply: it sends no attachments and leaves
        // the composer's chips alone for the next real message.
        const documentIds =
          isContinueSource(source)
            ? []
            : attachments.flatMap((a) => (a.status === 'done' && a.docId ? [a.docId] : []))
        let conversationId = selectedId
        setCreateError(null)
        if (!conversationId) {
          let conv: ConversationDetail
          try {
            conv = await api.createConversation(
              selectedHarnessId || undefined,
              landingFolders.map(toRef),
            )
          } catch (err) {
            // Nothing was created or sent: keep the text and folders, say why.
            setCreateError(err instanceof Error ? err.message : `Could not start the ${wording.noun}`)
            return
          }
          queryClient.setQueryData(['conversation', conv.id], conv)
          queryClient.invalidateQueries({ queryKey: ['conversations'] })
          setSelectedId(conv.id)
          setLandingOverride(null)
          conversationId = conv.id
        }
        if (source === 'composer') setDraft('')
        // onError (above) restores the text and follows a 409; nothing to add.
        await sendMutation.mutateAsync({ conversationId, text: trimmed, documentIds, source }).catch(() => undefined)
      })
    },
    [inFlight, queued, attachments, selectedId, selectedHarnessId, landingFolders, wording.noun, queryClient, sendMutation, sendLock],
  )

  // R16: the run ended — send the queued message.
  useEffect(() => {
    if (!shouldFlushQueue(queued, inFlight) || sendLock.held) return
    const text = queued!
    setQueued(null)
    void send(text, 'queued')
  }, [queued, inFlight, send, sendLock])

  const conversation = selectedId ? conversationQuery.data : undefined
  // The policy the composer's override is bound by: this conversation's own
  // harness, or — on the landing screen, before a conversation exists — the
  // harness the *next* message would actually create the conversation on: the
  // selected harness if one is picked, else the seeded chat harness the
  // backend would pick (api/chat.py::create_conversation selects the first
  // non-archived `task_profile == 'chat'` harness). Undefined if neither
  // resolves, which leaves the picker unfiltered rather than filtering
  // against a guess.
  const chatPolicy: ModelPolicy | undefined = (() => {
    const list = harnessesQuery.data ?? []
    const chatDefault = list.find((h) => h.task_profile === 'chat')
    if (conversation) {
      return (list.find((h) => h.id === conversation.harness_id) ?? chatDefault)?.model_policy
    }
    const selected = selectedHarnessId && list.find((h) => h.id === selectedHarnessId)
    return (selected || chatDefault)?.model_policy
  })()
  // The harness dropdown's own state: fixed to the conversation's harness
  // once one exists (a chat's harness never changes mid-conversation), else
  // the pending selection for the chat about to be created.
  const harnesses = harnessesQuery.data ?? []
  const harnessFixed = !!conversation
  const harnessSelectValue = conversation ? conversation.harness_id : selectedHarnessId

  const messages = conversation?.messages ?? []
  // The cohort composer's model label: who answered the latest reply. A pinned
  // harness model, when there is one, is shown instead (ModelLabel).
  const lastModel = [...messages].reverse().find((m) => m.role === 'assistant' && m.model_used)?.model_used ?? null
  const showLive = !!pending && pending.conversationId === selectedId
  const isLanding = !selectedId && !inFlight && messages.length === 0
  const threadLoading = !!selectedId && conversationQuery.isLoading && !pending

  return (
    <DocumentPaneLayout resetKey={selectedId}>
      {railOpen && (
        <SessionRail
          conversations={conversations}
          loading={conversationsQuery.isLoading}
          error={conversationsQuery.error as Error | null}
          selectedId={selectedId}
          onSelect={(id) => {
            if (inFlight) return
            setSelectedId(id)
          }}
          onNewChat={startNewChat}
          onCreatedInGroup={(conv) => {
            // R20: a session created inside a group; select it like a fresh chat.
            queryClient.setQueryData(['conversation', conv.id], conv)
            startNewChat()
            setSelectedId(conv.id)
          }}
          wording={wording}
        />
      )}

      <div className="chat-main">
        <div className="chat-topbar">
          <button
            className="icon-btn"
            title={railOpen ? wording.hideList : wording.showList}
            onClick={() => setRailOpen((o) => !o)}
            aria-label={wording.toggleList}
          >
            <PanelIcon />
          </button>
          <div className="chat-topbar-title">
            {conversation?.title ?? (isLanding ? wording.newChat : 'tret')}
          </div>
          {cohort && !isLanding && (
            <button
              type="button"
              className="session-summary-btn"
              aria-pressed={summaryOpen}
              onClick={toggleSummary}
              title="Credits, emissions and context for the whole session"
            >
              Session summary
            </button>
          )}
          <button className="icon-btn" title={wording.newChat} onClick={startNewChat} aria-label={wording.newChat}>
            <PlusIcon />
          </button>
        </div>

        {isLanding ? (
          <Landing
            draft={draft}
            onDraft={setDraft}
            onSend={send}
            busy={inFlight}
            models={modelsQuery.data ?? []}
            objective={objective}
            onObjectiveChange={setObjective}
            modelOverride={modelOverride}
            onModelOverrideChange={setModelOverride}
            policy={chatPolicy}
            harnesses={harnesses}
            harnessValue={harnessSelectValue}
            harnessFixed={harnessFixed}
            onHarnessChange={setSelectedHarnessId}
            attachments={attachments}
            onAddFiles={addFiles}
            onRemoveAttachment={removeAttachment}
            {...folderProps}
            error={createError}
          />
        ) : (
          <div className={cohort ? 'chat-with-panel' : 'chat-main-fill'} style={cohort ? undefined : { display: 'contents' }}>
          <div className={cohort ? 'chat-body-col' : undefined} style={cohort ? undefined : { display: 'contents' }}>
          <FolderChooserProvider value={openSavePicker}>
            <Thread
              messages={messages}
              loading={threadLoading}
              error={
                selectedId && !pending ? (conversationQuery.error as Error | null) : null
              }
              live={showLive ? { runId: pending.runId, stream } : null}
              wording={wording}
              sessionKey={selectedId}
              conversationId={selectedId}
              onContinue={(kind) =>
                void (kind === 'steps' ? send(CONTINUE_STEPS_PROMPT, 'continue_steps') : send(CONTINUE_PROMPT, 'continue'))
              }
              canContinue={!inFlight && !sendLock.held}
              onStop={pendingRunId ? () => cancelMutation.mutate(pendingRunId) : undefined}
              stopping={stopping}
              models={modelsQuery.data ?? []}
            />
            <div className="chat-composer-dock">
              <div className="chat-column">
                <Composer
                  value={draft}
                  onChange={setDraft}
                  onSend={() => void send(draft)}
                  busy={inFlight}
                  queued={queued}
                  onCancelQueued={() => setQueued(null)}
                  error={sendError}
                  onStop={pendingRunId ? () => cancelMutation.mutate(pendingRunId) : undefined}
                  stopping={stopping}
                  models={modelsQuery.data ?? []}
                  objective={objective}
                  onObjectiveChange={setObjective}
                  modelOverride={modelOverride}
                  onModelOverrideChange={setModelOverride}
                  policy={chatPolicy}
                  harnesses={harnesses}
                  harnessValue={harnessSelectValue}
                  harnessFixed={harnessFixed}
                  onHarnessChange={setSelectedHarnessId}
                  attachments={attachments}
                  onAddFiles={addFiles}
                  onRemoveAttachment={removeAttachment}
                  {...folderProps}
                  lastModel={lastModel}
                />
                {/* Cohort hides Approvals, so the hint would point nowhere. */}
                {!allAutoApproved && !cohort && (
                  <div className="chat-hint">
                    Responses are drafts — structured findings go to Approvals before they count.
                  </div>
                )}
              </div>
            </div>
            <FolderPickerModal
              open={savePickerOpen}
              onClose={() => setSavePickerOpen(false)}
              attached={folderList}
              onConfirm={(picked) => {
                setSavePickerOpen(false)
                addFolders(picked)
              }}
            />
          </FolderChooserProvider>
          </div>
          {cohort && summaryOpen && (
            <SessionPanel
              messages={messages}
              models={modelsQuery.data ?? []}
              onClose={toggleSummary}
            />
          )}
          </div>
        )}
      </div>
    </DocumentPaneLayout>
  )
}

// ── Empty landing ────────────────────────────────────────────────────────────

function Landing({
  draft,
  onDraft,
  onSend,
  busy,
  models,
  objective,
  onObjectiveChange,
  modelOverride,
  onModelOverrideChange,
  policy,
  harnesses,
  harnessValue,
  harnessFixed,
  onHarnessChange,
  attachments,
  onAddFiles,
  onRemoveAttachment,
  folders,
  folderBusy,
  folderError,
  onAddFolders,
  onRemoveFolder,
  connectReturnTo,
  error,
}: {
  draft: string
  onDraft: (v: string) => void
  onSend: (text: string) => void
  busy: boolean
  models: ModelInfo[]
  objective: string
  onObjectiveChange: (v: string) => void
  modelOverride: string
  onModelOverrideChange: (v: string) => void
  policy?: ModelPolicy
  harnesses: Harness[]
  harnessValue: string
  harnessFixed: boolean
  onHarnessChange: (v: string) => void
  attachments: Attachment[]
  onAddFiles: (files: File[]) => void
  onRemoveAttachment: (key: string) => void
  folders: SessionFolder[]
  folderBusy: boolean
  folderError: Error | null
  onAddFolders: (picked: SessionFolder[]) => void
  onRemoveFolder: (folder: SessionFolder) => void
  connectReturnTo?: string
  /** Why starting the conversation failed (nothing was created or sent). */
  error: string | null
}) {
  const lean = useEdition() === 'cohort'
  return (
    <div className="chat-landing">
      <div className="chat-column">
        <div className="chat-hero-mark">
          tret<span>_</span>
        </div>
        <h1 className="chat-hero-title">What can I help you assess?</h1>
        <p className="chat-hero-sub">
          {lean
            ? 'Ask in plain language, or use + to add your OneDrive folder first. Every turn is an auditable run.'
            : 'Ask in plain language. I delegate structured work to the right harness task, and every turn is an auditable run.'}
        </p>
        <Composer
          value={draft}
          onChange={onDraft}
          onSend={() => onSend(draft)}
          busy={busy}
          error={error}
          autoFocus
          models={models}
          objective={objective}
          onObjectiveChange={onObjectiveChange}
          modelOverride={modelOverride}
          onModelOverrideChange={onModelOverrideChange}
          policy={policy}
          harnesses={harnesses}
          harnessValue={harnessValue}
          harnessFixed={harnessFixed}
          onHarnessChange={onHarnessChange}
          attachments={attachments}
          onAddFiles={onAddFiles}
          onRemoveAttachment={onRemoveAttachment}
          folders={folders}
          folderBusy={folderBusy}
          folderError={folderError}
          onAddFolders={onAddFolders}
          onRemoveFolder={onRemoveFolder}
          connectReturnTo={connectReturnTo}
        />
        {/* The cohort edition's new session is just the message box and the
            "+" menu: members bring their own prompts and folders. */}
        {!lean && (
          <div className="chat-cards">
            {EXAMPLE_PROMPTS.map((ex) => (
              <button key={ex.prompt} className="chat-card" onClick={() => onSend(ex.prompt)}>
                <span className="chat-card-title">{ex.title}</span>
                <span className="chat-card-prompt">{ex.prompt}</span>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

// ── Thread ────────────────────────────────────────────────────────────────

/** R17: how close to the bottom still counts as "following". */
const FOLLOW_THRESHOLD_PX = 80

function Thread({
  messages,
  loading,
  error,
  live,
  wording,
  sessionKey,
  conversationId,
  onContinue,
  canContinue,
  onStop,
  stopping,
  models,
}: {
  wording: ChatWording
  /** Changes when the open session changes: the view re-sticks to the bottom. */
  sessionKey: string | null
  conversationId: string | null
  /** R01: sends the Continue prompt (`steps`: the reply stopped at its step limit). */
  onContinue: (kind: 'cut' | 'steps') => void
  canContinue: boolean
  /** Cohort progress strip's Stop: the same handler the composer uses. */
  onStop?: () => void
  stopping?: boolean
  models: ModelInfo[]
  messages: ChatMessage[]
  loading: boolean
  /** A failed fetch of the conversation. An empty thread and an unreachable one
   *  look identical otherwise, and the second must not read as the first. */
  error: Error | null
  live: { runId: string; stream: ReturnType<typeof useRunStream> } | null
}) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const canOpenDocuments = useCanOpen()('/documents')
  const liveTextLength = live?.stream.text.length ?? 0
  const liveItemCount = live?.stream.items.length ?? 0

  // R17: follow new content only while the reader is within ~80px of the
  // bottom. Scrolled further up, they are reading — leave them there and offer
  // a "Jump to latest" button instead.
  const stickRef = useRef(true)
  const [showJump, setShowJump] = useState(false)
  const onScroll = () => {
    const el = scrollRef.current
    if (!el) return
    const stick = el.scrollHeight - el.scrollTop - el.clientHeight <= FOLLOW_THRESHOLD_PX
    stickRef.current = stick
    setShowJump(!stick)
  }
  const jumpToLatest = () => {
    const el = scrollRef.current
    if (!el) return
    stickRef.current = true
    setShowJump(false)
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }
  // Opening another session starts at the bottom.
  useEffect(() => {
    stickRef.current = true
    setShowJump(false)
  }, [sessionKey])
  // Content that grows after it was added (result chips, checks, saved-file
  // chips arriving on a refetch, iframes and tables laying out) fires no scroll
  // event and changes none of the deps below: re-pin on any size change while
  // the reader is still stuck to the bottom. Scrolling up un-sticks (onScroll).
  useEffect(() => {
    const el = scrollRef.current
    const content = contentRef.current
    if (!el || !content || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => {
      if (stickRef.current) el.scrollTop = el.scrollHeight
    })
    observer.observe(content)
    observer.observe(el)
    return () => observer.disconnect()
  }, [])
  const lastRole = messages[messages.length - 1]?.role
  useEffect(() => {
    // The member's own just-sent message always brings them to the bottom.
    if (lastRole === 'user') stickRef.current = true
    const el = scrollRef.current
    if (!el) return
    if (stickRef.current) el.scrollTop = el.scrollHeight
    else setShowJump(el.scrollHeight - el.scrollTop - el.clientHeight > FOLLOW_THRESHOLD_PX)
  }, [messages.length, lastRole, liveTextLength, liveItemCount, loading])
  // A continued reply is shown as ONE turn; its "Continue" prompts are hidden.
  const items = threadItems(messages)
  const lastAssistantItem = items.reduce((acc, it, i) => (it.kind === 'assistant' ? i : acc), -1)

  // The persisted assistant message for `live.runId` can land (and start
  // rendering its own completed-turn chip) a render or two before the
  // `pending` state clears — without this check the same turn would briefly
  // show both the live ticker and the completed chip at once.
  const liveRunHasLanded =
    !!live && messages.some((m) => m.role === 'assistant' && m.run_id === live.runId)

  return (
    <div className="chat-scroll-wrap">
    <div className="chat-scroll" ref={scrollRef} onScroll={onScroll}>
      <div className="chat-column chat-messages" ref={contentRef}>
        {loading && (
          <div className="empty pulse" style={{ padding: '24px 0' }}>
            {wording.loading}
          </div>
        )}
        {error && (
          <div className="error-text" style={{ padding: '24px 0' }}>
            {wording.threadLoadFailed} — {error.message}
          </div>
        )}

        {items.map((item, itemNo) =>
          item.kind === 'user' ? (
            <div key={item.index} className="chat-turn user">
              <div className="chat-bubble-user">
                {item.message.content}
                {item.message.attachments && item.message.attachments.length > 0 && (
                  <div className="chat-bubble-attachments">
                    {item.message.attachments.map((a: ChatAttachment) =>
                      canOpenDocuments ? (
                        <Link
                          key={a.id}
                          className="chat-attachment-chip link"
                          to={`/documents?doc=${a.id}`}
                          title={`${a.filename} (${formatBytes(a.byte_size)}) — open in Documents`}
                        >
                          <PaperclipIcon />
                          <span className="chat-attachment-name">{a.filename}</span>
                          <span className="chat-attachment-meta">{formatBytes(a.byte_size)}</span>
                        </Link>
                      ) : (
                        // Documents is hidden in the cohort edition.
                        <span
                          key={a.id}
                          className="chat-attachment-chip"
                          title={`${a.filename} (${formatBytes(a.byte_size)})`}
                        >
                          <PaperclipIcon />
                          <span className="chat-attachment-name">{a.filename}</span>
                          <span className="chat-attachment-meta">{formatBytes(a.byte_size)}</span>
                        </span>
                      ),
                    )}
                  </div>
                )}
              </div>
            </div>
          ) : (
            <AssistantTurn
              key={item.index}
              turn={item}
              conversationId={conversationId}
              onContinue={itemNo === lastAssistantItem && !live ? onContinue : undefined}
              canContinue={canContinue}
              models={models}
            />
          ),
        )}

        {live && !liveRunHasLanded && (
          <LiveTurn runId={live.runId} stream={live.stream} onStop={onStop} stopping={stopping} />
        )}
      </div>
    </div>
    {showJump && (
      <button type="button" className="chat-jump" onClick={jumpToLatest}>
        Jump to latest ↓
      </button>
    )}
    </div>
  )
}

function AssistantAvatar() {
  return (
    <div className="chat-avatar">
      <span className="chat-avatar-slash" />
    </div>
  )
}

function AssistantTurn({
  turn,
  conversationId,
  onContinue,
  canContinue,
  models,
}: {
  models: ModelInfo[]
  /** One reply: its first message and the continuation replies joined to it. */
  turn: DisplayTurn
  conversationId: string | null
  /** Set only on the latest assistant reply; shown when it was cut off or ran out of steps. */
  onContinue?: (kind: 'cut' | 'steps') => void
  canContinue?: boolean
}) {
  const navigate = useNavigate()
  const cohort = useEdition() === 'cohort'
  const { parts } = turn
  const last = parts[parts.length - 1]
  // One document for the whole reply, so a code block cut mid-fence renders
  // whole. The server joins the same way when it previews or saves (and
  // addresses the reply by its FIRST message's index).
  const source = joinedContent(parts)
  const saveable = conversationId ? saveableBlocks(source) : []
  return (
    <div className="chat-turn assistant">
      <AssistantAvatar />
      <div className="chat-assistant-body">
        {parts.map((message, p) => {
          const activity = message.activity ?? []
          const hasDelegation = !!message.run_id && activity.some((a) => DELEGATION_TOOLS.has(a.tool))
          return (
            <div key={p} className="chat-turn-part">
              {activity.length > 0 && (
                <div className="chat-pills">
                  {activity.map((a, i) => (
                    <button
                      key={i}
                      className="chat-pill done"
                      title={message.run_id ? 'View the run for this turn' : undefined}
                      onClick={() => message.run_id && navigate(`/runs/${message.run_id}`)}
                    >
                      <GearIcon /> {cohort ? toolLabel(a.tool) : a.tool}
                      {a.summary && <span style={{ opacity: 0.65 }}> · {a.summary}</span>}
                    </button>
                  ))}
                </div>
              )}
              {hasDelegation && <DelegatedWorkDisclosure runId={message.run_id!} />}
              {/* Persisted activity only carries a summary today; the card renders
                  when an entry also carries the tool's result text. */}
              <BatchCards
                results={activity.map((a) => ({
                  tool: a.tool,
                  result: (a as { result?: unknown }).result,
                }))}
              />
            </div>
          )
        })}
        {/* MarkdownDoc renders its own wrapper, so it *is* the prose element —
            nesting it inside another `.chat-prose.md` would leave the
            first-child/last-child margin rules pointing at the wrapper instead of
            at the first heading. */}
        <MarkdownDoc
          source={source || '_(no output)_'}
          className="chat-prose md"
          conversationId={conversationId ?? undefined}
          messageIndex={turn.index}
          runId={turn.message.run_id}
        />
        {last.truncated && onContinue && (
          <div className="chat-cutoff" role="status">
            <span>This reply was cut off at the output limit.</span>
            <button type="button" onClick={() => onContinue('cut')} disabled={!canContinue}>
              Continue
            </button>
          </div>
        )}
        {(last.out_of_steps || last.stop_reason === 'out_of_steps') && onContinue && (
          <div className="chat-cutoff" role="status">
            <span>This reply stopped at the step limit. What it had so far was kept.</span>
            <button type="button" onClick={() => onContinue('steps')} disabled={!canContinue}>
              Continue
            </button>
          </div>
        )}
        {conversationId && saveable.length >= 2 && (
          <SaveAll conversationId={conversationId} messageIndex={turn.index} blocks={saveable} />
        )}
        {conversationId && (
          <DraftedFiles parts={parts} conversationId={conversationId} messageIndex={turn.index} />
        )}
        {/* Accounting stays honest: every part keeps its own cost/footprint line. */}
        {parts.map((message, p) => {
          const hasFootprint = message.cost_usd !== undefined
          return (
            <div key={p} className="chat-turn-part">
              <TurnResults runId={message.run_id} activity={message.activity ?? []} />

              {hasFootprint && cohort ? (
                <CohortReplyChips message={message} models={models} />
              ) : hasFootprint ? (
                <details className="chat-footprint">
                  <summary>
                    <ChevronIcon />
                    {message.status && message.status !== 'completed' && (
                      <span className="err">{message.status}</span>
                    )}
                    <FootprintChipLine message={message} />
                  </summary>
                  <div className="chat-footprint-body">
                    <FootprintDetail message={message} />
                  </div>
                </details>
              ) : (
                message.status &&
                message.status !== 'completed' && (
                  <div className="chat-turn-footer">
                    <span className="err">{message.status}</span>
                  </div>
                )
              )}

              <SavedFileChips files={message.saved_files} />
              <ChecksBar message={message} />

              {message.run_id && !(cohort && hasFootprint) && (
                <div className="chat-turn-footer">
                  <Link to={`/runs/${message.run_id}`} className="chat-viewrun">
                    view run
                  </Link>
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

/** Cohort reply footer: a few quiet chips (model, credits, CO₂e) and a Details
 *  toggle that opens the full footprint. One row per part keeps a continued
 *  reply's per-part cost honest. */
function CohortReplyChips({ message, models }: { message: ChatMessage; models: ModelInfo[] }) {
  const [open, setOpen] = useState(false)
  const failed = message.status && message.status !== 'completed'
  const co2eRange =
    message.co2e_g_low !== null &&
    message.co2e_g_low !== undefined &&
    message.co2e_g_high !== null &&
    message.co2e_g_high !== undefined
      ? `Estimate, range ${formatGrams(message.co2e_g_low)} to ${formatGrams(message.co2e_g_high)} CO₂e`
      : 'Estimate from token counts, never measured'
  return (
    <>
      <div className="reply-chips">
        {failed && <span className="reply-chip err">{message.status}</span>}
        {message.model_used && (
          <span className="reply-chip" title={message.model_used}>
            {modelDisplayName(message.model_used, models)}
          </span>
        )}
        <span className="reply-chip" title="Exact: per-token list prices are published.">
          {formatCredits(message.cost_usd ?? 0)} credits
        </span>
        {message.co2e_g !== null && message.co2e_g !== undefined && (
          <span className="reply-chip" title={co2eRange}>
            {formatGrams(message.co2e_g)} CO₂e
          </span>
        )}
        <button
          type="button"
          className="reply-chip"
          aria-expanded={open}
          onClick={() => setOpen((o) => !o)}
        >
          Details
        </button>
      </div>
      {open && (
        <div className="reply-details">
          <FootprintDetail message={message} />
          {message.run_id && (
            <div className="chat-turn-footer">
              <Link to={`/runs/${message.run_id}`} className="chat-viewrun">
                view run
              </Link>
            </div>
          )}
        </div>
      )}
    </>
  )
}

/** The compact, always-rendered line: model, cost, estimated carbon with its
 *  range, the same-token counterfactual in coarse language, and money saved — an
 *  em-dash (never 0) for whatever part the backend did not estimate, and the
 *  surcharge case named and colored, sign preserved, never shown as a positive
 *  "saving".
 *
 *  The comparison used to read "98.3% lighter than frontier". That decimal was
 *  the ratio of two estimated constants and implied a precision neither side has,
 *  so it now reads "~50x lighter than frontier" — the size of the difference,
 *  which is the part that is actually reliable. */
function FootprintChipLine({ message }: { message: ChatMessage }) {
  const framing = avoidedFraming(message.avoided_co2e_g)
  const comparison = coarseComparison(message.co2e_g, message.energy?.baseline?.co2e_g)
  const money = avoidedMoneyFraming(message.avoided_usd)
  // Coarse language when both sides of the ratio are there; otherwise the tone
  // alone, which is all a run recorded before the baseline existed supports.
  let avoidedText = '—'
  let avoidedColor: string | undefined
  if (comparison.tone !== 'unknown') {
    avoidedText =
      comparison.tone === 'even' ? 'level with frontier' : `${comparison.text} than frontier`
    avoidedColor = comparison.color
  } else if (framing.tone === 'saving' || framing.tone === 'surcharge') {
    avoidedText = framing.tone === 'saving' ? 'lighter than frontier' : 'surcharge vs frontier'
    avoidedColor = framing.color
  } else if (framing.tone === 'even') {
    avoidedText = 'level with frontier'
  }
  return (
    <span className="chip-footprint">
      {message.model_used && <span>{shortModelName(message.model_used)}</span>}
      <span className="sep">·</span>
      <span title="Exact: per-token list prices are published, so the dollar figure is arithmetic.">
        {formatCost(message.cost_usd)}
      </span>
      <span className="sep">·</span>
      <span
        title={`Estimated from token counts — never measured. ${
          message.co2e_g_low === null || message.co2e_g_low === undefined ? '' : BAND_SHORT
        }`}
      >
        {formatCo2eWithBand(message.co2e_g, message.co2e_g_low, message.co2e_g_high)} CO₂e (est.)
      </span>
      <span className="sep">·</span>
      <span style={{ color: avoidedColor }} title={`${framing.note} ${comparison.note}`}>
        {avoidedText}
      </span>
      {message.avoided_usd !== null && message.avoided_usd !== undefined && (
        <>
          <span className="sep">·</span>
          <span style={{ color: money.color }} title={`${money.note} ${MONEY_PCT_PRECISION_NOTE}`}>
            {formatCostSigned(message.avoided_usd)} vs frontier
            {message.avoided_usd_pct !== null && message.avoided_usd_pct !== undefined && (
              <> ({moneyPctCompact(message.avoided_usd_pct)})</>
            )}
          </span>
        </>
      )}
    </span>
  )
}

/** Everything behind the click: routing rationale, token breakdown, and the
 *  full scope/baseline/derivation (EnergyDetail → EmissionsCalc), reused
 *  verbatim rather than re-implemented for chat. */
function FootprintDetail({ message }: { message: ChatMessage }) {
  const showCache = message.cache_read_tokens !== undefined || message.cache_write_tokens !== undefined
  return (
    <div className="stack" style={{ gap: 12 }}>
      <div className="row" style={{ flexWrap: 'wrap' }}>
        <RoutingBadge routing={message.routing ?? null} />
      </div>
      {(message.input_tokens !== undefined || showCache) && (
        <div className="config-stats" style={{ gap: 24 }}>
          {message.input_tokens !== undefined && (
            <div className="config-stat">
              <div className="mono-label">Tokens in / out</div>
              <div className="mono-body">
                {formatTokens(message.input_tokens)} / {formatTokens(message.output_tokens)}
              </div>
            </div>
          )}
          {showCache && (
            <div className="config-stat">
              <div className="mono-label">Cache read / write</div>
              <div className="mono-body" title="Cache reads bill at a discount; cache writes are a full pass.">
                {formatTokens(message.cache_read_tokens)} / {formatTokens(message.cache_write_tokens)}
              </div>
            </div>
          )}
        </div>
      )}
      {message.energy ? (
        <>
          <EnergyDetail energy={message.energy} />
          <WaterPanel energy={message.energy} />
          <MethodV3Line method={message.method_v3} />
        </>
      ) : (
        <div className="empty" style={{ padding: '4px 0' }}>
          No carbon estimate recorded for this turn.
        </div>
      )}
    </div>
  )
}

function LiveTurn({
  runId,
  stream,
  onStop,
  stopping,
}: {
  runId: string
  stream: ReturnType<typeof useRunStream>
  onStop?: () => void
  stopping?: boolean
}) {
  const navigate = useNavigate()
  const cohort = useEdition() === 'cohort'
  const toolCalls = stream.items.filter((i) => i.kind === 'tool_call')
  const finalizing = stream.done
  const usage = stream.usage
  const reconnecting = stream.connection === 'reconnecting'
  // `closed` before the run finished means the live view gave up, not the run.
  const disconnected = stream.connection === 'closed' && !stream.done
  return (
    <div className="chat-turn assistant">
      <AssistantAvatar />
      <div className="chat-assistant-body">
        {cohort && (
          <WorkStrip stream={stream} onStop={onStop} stopping={stopping} />
        )}
        {!cohort && toolCalls.length > 0 && (
          <div className="chat-pills">
            {toolCalls.map((tc, i) => (
              <button
                key={i}
                className="chat-pill running"
                onClick={() => navigate(`/runs/${runId}`)}
                title="View the run for this turn"
              >
                <GearIcon />{' '}
                {tc.tool === 'run_harness_task'
                  ? `running ${String(tc.arguments['task_type'] ?? 'task')}…`
                  : `${tc.tool}…`}
              </button>
            ))}
          </div>
        )}
        <DelegatedWork items={stream.delegations} />
        <BatchCards
          results={stream.items.flatMap((i) =>
            i.kind === 'tool_result' && !i.error ? [{ tool: i.tool, result: i.result }] : [],
          )}
        />
        {stream.text ? (
          <div className="chat-prose">
            <span style={{ whiteSpace: 'pre-wrap' }}>{stream.text}</span>
            {!finalizing && <span className="chat-caret" />}
          </div>
        ) : (
          <div className="chat-thinking">
            <span className="chat-caret" /> {finalizing ? 'finalizing…' : 'thinking…'}
          </div>
        )}
        <TurnResults runId={runId} live={stream} />
        {stream.truncated && (
          <div className="chat-cutoff" role="status">
            <span>This reply was cut off at the output limit.</span>
          </div>
        )}
        {/* Only the engine's own verdict is rendered as an error. A dropped
            connection is reported below in the status slot instead — telling a
            user their turn failed because their wifi hiccuped is a lie. */}
        {stream.error && <div className="error-text" style={{ marginTop: 8 }}>{stream.error}</div>}
        {stream.budget && (
          <div
            className="mono-label"
            style={{ marginTop: 8, color: 'var(--amber)' }}
            title={`${formatTokens(stream.budget.output_tokens)} of ${formatTokens(stream.budget.budget)} budgeted output tokens — the model was asked to finalize with what it already retrieved.`}
          >
            output budget reached — wrapping up
          </div>
        )}
        <div className="chat-turn-footer">
          {(!cohort || reconnecting || disconnected) && (
          <span className={reconnecting || !disconnected ? 'pulse' : undefined}>
            {reconnecting
              ? 'reconnecting'
              : disconnected
                ? 'Connection dropped. The reply is still being generated and will appear here.'
                : finalizing
                  ? 'finalizing'
                  : 'streaming'}
          </span>
          )}
          {!cohort && usage && (
            <span
              title={`cache ${formatTokens(usage.cache_read_tokens)} read / ${formatTokens(usage.cache_write_tokens)} write`}
            >
              {formatTokens(usage.input_tokens)} in / {formatTokens(usage.output_tokens)} out
            </span>
          )}
          {!cohort && usage && <span>{formatCost(usage.cost_usd)}</span>}
          {/* Rendered unconditionally: the ticker holds its own width and shows
              em-dashes until the first usage frame, so the footer never reflows. */}
          {!cohort && <LiveFootprint usage={usage} />}
          {!cohort && (
            <Link to={`/runs/${runId}`} className="chat-viewrun">
              view run
            </Link>
          )}
        </div>
      </div>
    </div>
  )
}

/** Cohort progress strip while Tret works: one status line (step, credits so
 *  far, Stop) and a plain-words steps line. No estimate of how many steps are
 *  left, because there is no honest one. */
function WorkStrip({
  stream,
  onStop,
  stopping,
}: {
  stream: ReturnType<typeof useRunStream>
  onStop?: () => void
  stopping?: boolean
}) {
  const calls = stream.items.filter((i) => i.kind === 'tool_call')
  const resultIds = new Set(stream.items.flatMap((i) => (i.kind === 'tool_result' ? [i.id] : [])))
  const { segments, trimmed } = liveSteps(
    calls.map((c) => ({ id: c.id, tool: c.tool, done: resultIds.has(c.id) })),
  )
  const cost = stream.usage?.cost_usd
  return (
    <div className="work-strip" role="status">
      <div className="work-strip-line">
        <span className="grow">
          Working
          {calls.length > 0 && <> · step {calls.length}</>}
          {cost !== undefined && <> · {formatCredits(cost)} credits so far</>}
        </span>
        {onStop && (
          <button type="button" className="work-strip-stop" onClick={onStop} disabled={stopping}>
            {stopping ? 'Stopping…' : 'Stop'}
          </button>
        )}
      </div>
      {segments.length > 0 && (
        <div className="work-strip-steps">
          {trimmed && '… · '}
          {segments.map((seg, i) => (
            <span key={i}>
              {i > 0 && ' · '}
              {seg.done ? `✓ ${seg.text}` : <b>{seg.text}</b>}
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

// ── Composer ──────────────────────────────────────────────────────────────

const MAX_TEXTAREA_PX = 200

function Composer({
  value,
  onChange,
  onSend,
  busy,
  queued,
  onCancelQueued,
  error,
  onStop,
  stopping,
  autoFocus,
  models,
  objective,
  onObjectiveChange,
  modelOverride,
  onModelOverrideChange,
  policy,
  harnesses,
  harnessValue,
  harnessFixed,
  onHarnessChange,
  attachments,
  onAddFiles,
  onRemoveAttachment,
  folders,
  folderBusy,
  folderError,
  onAddFolders,
  onRemoveFolder,
  connectReturnTo,
  lastModel,
}: {
  value: string
  onChange: (v: string) => void
  onSend: () => void
  /** A reply is running. The box stays editable (R16): sending queues one message. */
  busy: boolean
  /** The message waiting for the run to finish, if any. */
  queued?: string | null
  onCancelQueued?: () => void
  error: string | null
  /** Set while a reply with a known run id is in flight: the send button
   *  becomes a Stop button. Absent (no run id yet) keeps the inert dot. */
  onStop?: () => void
  stopping?: boolean
  autoFocus?: boolean
  models: ModelInfo[]
  objective: string
  onObjectiveChange: (v: string) => void
  modelOverride: string
  onModelOverrideChange: (v: string) => void
  policy?: ModelPolicy
  harnesses: Harness[]
  harnessValue: string
  harnessFixed: boolean
  onHarnessChange: (v: string) => void
  attachments: Attachment[]
  onAddFiles: (files: File[]) => void
  onRemoveAttachment: (key: string) => void
  folders: SessionFolder[]
  folderBusy: boolean
  folderError: Error | null
  onAddFolders: (picked: SessionFolder[]) => void
  onRemoveFolder: (folder: SessionFolder) => void
  /** In-app path the "+" menu's Microsoft sign-in returns to. */
  connectReturnTo?: string
  /** The model that answered this session's latest reply (cohort model label). */
  lastModel?: string | null
}) {
  // Cohort: Priority and the model label sit inside the box, bottom right,
  // with the text on its own row above them.
  const lean = useEdition() === 'cohort'
  const [pickerOpen, setPickerOpen] = useState(false)
  const ref = useRef<HTMLTextAreaElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const [dragging, setDragging] = useState(false)
  // dragenter/leave fire for every child crossed; count them so the highlight
  // only drops when the pointer really leaves the composer.
  const dragDepth = useRef(0)
  const blockReason = attachmentBlockReason(attachments)

  // Auto-grow up to a cap, then scroll.
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, MAX_TEXTAREA_PX)}px`
  }, [value])

  // Autofocus, and refocus when a turn completes.
  useEffect(() => {
    if (!busy) ref.current?.focus()
  }, [busy])

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      // `send` itself holds the synchronous lock (R15); this only skips Enter
      // when a message is already queued, so the typed text is kept as is.
      if (!blockReason && !(busy && queued)) onSend()
    }
  }

  const hasFiles = (e: DragEvent) => Array.from(e.dataTransfer.types).includes('Files')
  const onDragEnter = (e: DragEvent) => {
    if (!hasFiles(e)) return
    e.preventDefault()
    dragDepth.current += 1
    setDragging(true)
  }
  const onDragOver = (e: DragEvent) => {
    if (!hasFiles(e)) return
    e.preventDefault()
    setDragging(true)
  }
  const onDragLeave = (e: DragEvent) => {
    if (!hasFiles(e)) return
    dragDepth.current = Math.max(0, dragDepth.current - 1)
    if (dragDepth.current === 0) setDragging(false)
  }
  const onDrop = (e: DragEvent) => {
    if (!hasFiles(e)) return
    e.preventDefault()
    dragDepth.current = 0
    setDragging(false)
    const files = Array.from(e.dataTransfer.files)
    if (files.length > 0) onAddFiles(files)
  }

  // The same three pieces in either layout: the "+" menu (with its hidden file
  // input), the text box, and Send/Stop.
  const plusMenu = (
    <>
      <ComposerPlusMenu
        disabled={false}
        folderDisabled={folderBusy}
        onUploadFiles={() => fileInputRef.current?.click()}
        onAddFolder={() => setPickerOpen(true)}
        returnTo={connectReturnTo}
      />
      <input
        ref={fileInputRef}
        type="file"
        multiple
        hidden
        onChange={(e) => {
          const files = Array.from(e.target.files ?? [])
          e.target.value = ''
          if (files.length > 0) onAddFiles(files)
        }}
      />
    </>
  )
  const textarea = (
    <textarea
      ref={ref}
      rows={1}
      value={value}
      placeholder={busy ? 'Type your next message — it sends when Tret finishes' : 'Message tret…'}
      onChange={(e) => onChange(e.target.value)}
      onKeyDown={onKeyDown}
      autoFocus={autoFocus}
    />
  )
  const sendButtons = (
    <>
      {busy && onStop && (
        <button
          className="chat-send"
          onClick={onStop}
          disabled={stopping}
          aria-label="Stop reply"
          title="Stops this reply. You are charged only for work done so far."
        >
          <StopIcon />
        </button>
      )}
      {(!busy || !onStop || value.trim() !== '') && (
        <button
          className="chat-send"
          onClick={onSend}
          disabled={!value.trim() || !!blockReason || (busy && !!queued)}
          aria-label={busy ? 'Queue message' : 'Send message'}
          title={
            blockReason ??
            (busy ? (queued ? 'One message is already queued' : 'Queue — sends when Tret finishes') : 'Send (Enter)')
          }
        >
          <SendIcon />
        </button>
      )}
    </>
  )

  return (
    <div
      className={`chat-composer${dragging ? ' drag' : ''}`}
      onDragEnter={onDragEnter}
      onDragOver={onDragOver}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
    >
      {error && <div className="error-text" style={{ marginBottom: 8 }}>{error}</div>}
      {queued && (
        <div className="chat-queued">
          <span className="chat-queued-label">Sends when Tret finishes</span>
          <span className="chat-queued-text" title={queued}>
            {queued}
          </span>
          <button type="button" className="chat-queued-cancel" onClick={onCancelQueued} aria-label="Cancel queued message">
            ✕
          </button>
        </div>
      )}
      <ComposerControls
        models={models}
        objective={objective}
        onObjectiveChange={onObjectiveChange}
        modelOverride={modelOverride}
        onModelOverrideChange={onModelOverrideChange}
        policy={policy}
        harnesses={harnesses}
        harnessValue={harnessValue}
        harnessFixed={harnessFixed}
        onHarnessChange={onHarnessChange}
      />
      {attachments.length > 0 && (
        <div className="chat-attachments">
          {attachments.map((a) => (
            <span
              key={a.key}
              className={`chat-attachment-chip ${a.status}`}
              title={a.status === 'error' ? `${a.filename} — ${a.error ?? 'Upload failed'}` : a.filename}
            >
              <PaperclipIcon />
              <span className="chat-attachment-name">{a.filename}</span>
              <span className="chat-attachment-meta">
                {formatBytes(a.size)}
                {a.status === 'uploading' && (
                  <>
                    {' · '}
                    <span className="pulse">uploading…</span>
                  </>
                )}
                {a.status === 'error' && ' · failed'}
              </span>
              <button
                type="button"
                className="chat-attachment-remove"
                aria-label={`Remove ${a.filename}`}
                onClick={() => onRemoveAttachment(a.key)}
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      <FolderChips folders={folders} busy={folderBusy} error={folderError} onRemove={onRemoveFolder} />
      <FolderPickerModal
        open={pickerOpen}
        onClose={() => setPickerOpen(false)}
        attached={folders}
        onConfirm={(picked) => {
          setPickerOpen(false)
          onAddFolders(picked)
        }}
      />
      <div className={`chat-inputbox${lean ? ' stacked' : ''}`}>
        {lean ? (
          <>
            {textarea}
            <div className="chat-inputbar">
              {plusMenu}
              <span className="chat-inputbar-spacer" />
              <ModelLabel lastModel={lastModel} policy={policy} models={models} />
              <PriorityMenu objective={objective} onChange={onObjectiveChange} />
              {sendButtons}
            </div>
          </>
        ) : (
          <>
            {plusMenu}
            {textarea}
            {sendButtons}
          </>
        )}
      </div>
    </div>
  )
}

/** Model-selection controls: which objective the router optimizes for, and an
 *  optional model pin, both for this message only. Neither pre-selects
 *  anything — the empty option is always "use the harness's configured
 *  default" and is visibly labelled as such, never silently guessed. */
function ComposerControls({
  models,
  objective,
  onObjectiveChange,
  modelOverride,
  onModelOverrideChange,
  policy,
  harnesses,
  harnessValue,
  harnessFixed,
  onHarnessChange,
}: {
  models: ModelInfo[]
  objective: string
  onObjectiveChange: (v: string) => void
  modelOverride: string
  onModelOverrideChange: (v: string) => void
  policy?: ModelPolicy
  harnesses: Harness[]
  harnessValue: string
  harnessFixed: boolean
  onHarnessChange: (v: string) => void
}) {
  // A per-turn override the chat harness's policy would refuse is called out
  // here rather than discovered as a failed run after the message is sent.
  const overrideProblem = overrideWarning(modelOverride, models, policy)
  // The cohort edition keeps the composer to text, attachments and folders:
  // no harness, objective or model picker, so members get the default routing.
  const lean = useEdition() === 'cohort'
  // The value picked for a chat that no longer exists in the harness list
  // (deleted since, or — while fixed — a harness this account can no longer
  // see) still needs its own option, same reasoning as ModelSelect: dropping
  // it would make the select silently fall back to a different harness.
  const harnessKnown = harnesses.some((h) => h.id === harnessValue)
  // R27: cohort shows the objective as "Priority", inside the input box next
  // to Send (PriorityMenu, rendered by Composer), so nothing sits above it.
  if (lean) return null
  return (
    <div className="chat-controls">
      <span className="chat-control">
        <select
          className="chat-control-select"
          value={harnessValue}
          onChange={(e) => onHarnessChange(e.target.value)}
          disabled={harnessFixed}
          title={
            harnessFixed
              ? 'harness is fixed when a chat starts'
              : 'Which harness this new chat runs on'
          }
          aria-label="Harness for this chat"
        >
          <option value="">harness: default</option>
          {harnesses.map((h) => (
            <option key={h.id} value={h.id}>
              harness: {h.name}
            </option>
          ))}
          {harnessValue && !harnessKnown && (
            <option value={harnessValue} disabled>
              harness: {harnessValue} (not found)
            </option>
          )}
        </select>
      </span>
      <span className="chat-control">
        <select
          className="chat-control-select"
          value={objective}
          onChange={(e) => onObjectiveChange(e.target.value)}
          title={objective ? objectiveDescription(objective) : 'Using the harness default objective'}
          aria-label="Routing objective for this message"
        >
          <option value="">objective: using harness default</option>
          {ROUTING_OBJECTIVES.map((o) => (
            <option key={o} value={o} title={objectiveDescription(o)}>
              objective: {o}
            </option>
          ))}
        </select>
      </span>
      <span className="chat-control" style={{ maxWidth: 260 }}>
        <ModelSelect
          models={models}
          value={modelOverride}
          onChange={onModelOverrideChange}
          emptyLabel="model: using harness default"
          policy={policy}
        />
      </span>
      {overrideProblem && (
        <span className="error-text" style={{ flexBasis: '100%', fontSize: 'var(--fs-xs)' }}>
          {overrideProblem}
        </span>
      )}
    </div>
  )
}

// ── Icons ─────────────────────────────────────────────────────────────────

function SendIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M12 19V5M5 12l7-7 7 7" />
    </svg>
  )
}

function PaperclipIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" />
    </svg>
  )
}

function StopIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <rect x="5" y="5" width="14" height="14" rx="2" />
    </svg>
  )
}

/** Rotates via `.chat-footprint[open] &` — points right closed, down open. */
function ChevronIcon() {
  return (
    <svg
      className="fp-caret"
      width="10"
      height="10"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d="M9 18l6-6-6-6" />
    </svg>
  )
}

function PlusIcon() {
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M12 5v14M5 12h14" />
    </svg>
  )
}

function PanelIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M9 4v16" />
    </svg>
  )
}

function GearIcon() {
  return (
    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ verticalAlign: '-1px' }}>
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
    </svg>
  )
}

// ── Helpers ───────────────────────────────────────────────────────────────

