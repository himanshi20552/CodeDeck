import React from "react";
import { Alert, Pressable, ScrollView, StyleSheet, Text, View } from "react-native";
import { api } from "../api/client";
import { useRemote } from "../api/useRemote";
import { normalizeActivity } from "../api/activity.mjs";
import { activityViewState } from "../api/activityState.mjs";
import { colors } from "../theme";
import { formatDate, LoadingState, MessageState, PageTitle, Panel, StatusPill } from "../components/common";

export default function NotificationsScreen({ onApproval }: { onApproval: (id: number) => void }) {
  const { data, loading, error, refresh } = useRemote(() => api.monitoring());
  const approvals = useRemote(api.approvalHistory);
  const notifications = useRemote(api.notifications);
  const entries = normalizeActivity(data, approvals.data);
  const state = activityViewState({ loading, error, entries });
  return <ScrollView contentContainerStyle={styles.content}>
    <PageTitle title="Activity" subtitle="Recent alerts, deployments and repository events reported by CodeDeck." />
    <Panel style={styles.note}><Text style={styles.noteTitle}>In-app activity feed</Text><Text style={styles.body}>Release and deployment updates are saved by CodeDeck and sync while the app is open. Operating-system push notifications are not configured.</Text></Panel>
    <View style={styles.sectionHead}><Text style={styles.sectionTitle}>Notifications</Text><View style={styles.actions}>{(notifications.data?.unread_count ?? 0) > 0 ? <Pressable accessibilityRole="button" onPress={async () => { try { await api.readAllNotifications(); notifications.refresh(); } catch (error) { Alert.alert("Could not update notifications", error instanceof Error ? error.message : "Please try again."); } }}><Text style={styles.link}>Mark read</Text></Pressable> : null}{notifications.data?.items.some(item => Boolean(item.read_at)) ? <Pressable accessibilityRole="button" onPress={() => Alert.alert("Clear read notifications?", "This removes dismissed notification copies. Release and deployment history remain available.", [{ text: "Cancel", style: "cancel" }, { text: "Clear", style: "destructive", onPress: async () => { try { await api.clearReadNotifications(); notifications.refresh(); } catch (error) { Alert.alert("Could not clear notifications", error instanceof Error ? error.message : "Please try again."); } } }])}><Text style={styles.clear}>Clear read</Text></Pressable> : null}</View></View>
    {notifications.loading && !notifications.data ? <LoadingState label="Loading notifications…" /> : null}
    {notifications.error ? <MessageState title="Notifications unavailable" detail={notifications.error} action={<Text onPress={notifications.refresh} style={styles.link}>Retry</Text>} /> : null}
    {!notifications.error && notifications.data?.items.length === 0 ? <Panel><Text style={styles.body}>You’re all caught up.</Text></Panel> : null}
    {notifications.data?.items.map(item => <Pressable key={item.id} accessibilityRole="button" accessibilityLabel={`${item.title}. ${item.message}`} onPress={async () => {
      try {
        if (!item.read_at) { await api.readNotification(item.id); notifications.refresh(); }
        if (item.approval_id) onApproval(item.approval_id);
      } catch (error) { Alert.alert("Could not open notification", error instanceof Error ? error.message : "Please try again."); }
    }}><Panel style={item.read_at ? styles.entry : { ...styles.entry, ...styles.unread }}><View style={styles.row}><Text style={styles.kind}>{item.type.replaceAll("_", " ")}</Text><StatusPill status={item.severity} /></View><Text style={styles.title}>{item.title}</Text><Text style={styles.body}>{item.message}</Text><Text style={styles.time}>{formatDate(item.created_at)}{item.approval_id ? " · Tap to review release" : ""}</Text></Panel></Pressable>)}
    <Text style={styles.sectionTitle}>Recent activity</Text>
    {state === "loading" ? <LoadingState label="Loading recent activity…" /> : state === "error" ? <MessageState title="Activity unavailable" detail={error || "The monitoring service could not be reached."} action={<Text onPress={refresh} style={styles.link}>Refresh</Text>} /> : null}
    {!approvals.loading && approvals.error ? <Panel style={styles.authError}><Text style={styles.authErrorTitle}>Release activity unavailable</Text><Text style={styles.body}>{approvals.error}</Text></Panel> : null}
    {state === "empty" && !notifications.data?.items.length ? <MessageState title="No recent activity" detail="No monitoring alerts, deployment events or file activity are recorded." /> : null}
    {state === "content" && entries.map((entry) => <Panel key={entry.key} style={styles.entry}><View style={styles.row}><Text style={styles.kind}>{entry.kind}</Text><StatusPill status={entry.status} /></View><Text style={styles.title}>{entry.title}</Text>{entry.detail ? <Text style={styles.body}>{entry.detail}</Text> : null}<Text style={styles.time}>{formatDate(entry.time)}</Text></Panel>)}
  </ScrollView>;
}

const styles = StyleSheet.create({ content: { padding: 18, paddingBottom: 40, gap: 11 }, note: { backgroundColor: colors.blueSoft, borderColor: "#D5E2F5", gap: 6 }, noteTitle: { color: colors.blue, fontWeight: "700", fontSize: 14 }, authError: { backgroundColor: colors.amberSoft, borderColor: "#F1D99A", gap: 6 }, authErrorTitle: { color: colors.amber, fontWeight: "700", fontSize: 13 }, body: { color: colors.secondary, fontSize: 13, lineHeight: 19 }, entry: { gap: 7 }, unread: { borderColor: colors.blue, backgroundColor: colors.blueSoft }, row: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" }, sectionHead: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" }, actions: { flexDirection: "row", alignItems: "center", gap: 14 }, sectionTitle: { color: colors.ink, fontSize: 15, fontWeight: "700" }, kind: { color: colors.secondary, fontWeight: "700", fontSize: 11, textTransform: "uppercase" }, title: { color: colors.ink, fontSize: 14, fontWeight: "700" }, time: { color: colors.muted, fontSize: 11 }, link: { color: colors.blue, fontWeight: "700" }, clear: { color: colors.secondary, fontWeight: "700" }, });
