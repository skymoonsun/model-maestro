'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Copy, Eye, EyeOff, RefreshCw } from 'lucide-react';
import { toast } from 'sonner';
import { apiErrorMessage, getSessionRole, meApi, setSession } from '@/lib/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';

const usd = (value: number) => `$${value.toFixed(value >= 1 ? 2 : 4)}`;
const count = (value: number) => value.toLocaleString();

function ApiKeyCard({ token }: { token: string | null }) {
    const queryClient = useQueryClient();
    const [shown, setShown] = useState(false);
    const refresh = useMutation({
        mutationFn: meApi.refreshApiKey,
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: ['me'] });
            setShown(true);
            toast.success('New API key issued. The old one no longer works.');
        },
        onError: (error) => toast.error(apiErrorMessage(error)),
    });

    return (
        <Card>
            <CardHeader>
                <CardTitle>API key</CardTitle>
                <CardDescription>
                    Send it as <code>Authorization: Bearer …</code> to the model endpoints. It does not expire.
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
                <div className="flex gap-2">
                    <Input readOnly value={shown ? token || '' : '•'.repeat(32)} className="font-mono text-xs" />
                    <Button variant="outline" size="icon" onClick={() => setShown(!shown)} aria-label="Show or hide the key">
                        {shown ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                    </Button>
                    <Button
                        variant="outline" size="icon" aria-label="Copy the key"
                        onClick={() => { navigator.clipboard.writeText(token || ''); toast.success('Copied'); }}
                    >
                        <Copy className="h-4 w-4" />
                    </Button>
                </div>
                <Button
                    variant="outline" size="sm" disabled={refresh.isPending}
                    onClick={() => {
                        if (window.confirm('Replace the API key? Everything using the current key stops working.')) refresh.mutate();
                    }}
                >
                    <RefreshCw className="h-4 w-4 mr-2" /> Replace key
                </Button>
            </CardContent>
        </Card>
    );
}

function PasswordCard({ hasPassword, username }: { hasPassword: boolean; username: string }) {
    const queryClient = useQueryClient();
    const [current, setCurrent] = useState('');
    const [next, setNext] = useState('');
    const change = useMutation({
        mutationFn: () => meApi.changePassword(hasPassword ? current : null, next),
        onSuccess: (data) => {
            // Other sessions ended; this one continues with the fresh token.
            setSession({ token: data.token, role: getSessionRole(), username });
            setCurrent('');
            setNext('');
            queryClient.invalidateQueries({ queryKey: ['me'] });
            toast.success(hasPassword ? 'Password changed' : 'Password set');
        },
        onError: (error) => toast.error(apiErrorMessage(error)),
    });

    return (
        <Card>
            <CardHeader>
                <CardTitle>{hasPassword ? 'Change password' : 'Set a password'}</CardTitle>
                <CardDescription>
                    {hasPassword
                        ? 'Changing it signs you out everywhere else.'
                        : 'With a password you can sign in without your API key.'}
                </CardDescription>
            </CardHeader>
            <CardContent>
                <form
                    className="space-y-3 max-w-sm"
                    onSubmit={(event) => { event.preventDefault(); change.mutate(); }}
                >
                    {hasPassword && (
                        <Input type="password" placeholder="Current password" autoComplete="current-password"
                            value={current} onChange={(e) => setCurrent(e.target.value)} />
                    )}
                    <Input type="password" placeholder="New password (at least 8 characters)" autoComplete="new-password"
                        value={next} onChange={(e) => setNext(e.target.value)} />
                    <Button type="submit" size="sm" disabled={change.isPending || next.length < 8 || (hasPassword && !current)}>
                        {hasPassword ? 'Change password' : 'Set password'}
                    </Button>
                </form>
            </CardContent>
        </Card>
    );
}

export default function MePage() {
    const [days, setDays] = useState(30);
    const profile = useQuery({ queryKey: ['me'], queryFn: meApi.profile });
    const models = useQuery({ queryKey: ['me', 'models'], queryFn: meApi.models });
    const usage = useQuery({ queryKey: ['me', 'usage', days], queryFn: () => meApi.usage(days) });

    if (profile.isLoading) return <Skeleton className="h-64 w-full" />;
    if (profile.error || !profile.data) {
        return <p className="text-sm text-destructive">{apiErrorMessage(profile.error)}</p>;
    }
    const account = profile.data;

    return (
        <div className="space-y-6">
            <Card>
                <CardHeader>
                    <CardTitle className="flex items-center gap-2">
                        {account.username} <Badge variant="secondary">{account.role}</Badge>
                    </CardTitle>
                    <CardDescription>
                        Requests: {account.limits.request_limit ?? 'unlimited'} · Tokens: {account.limits.token_limit ?? 'unlimited'} ·{' '}
                        {account.access.has_all_models ? 'All models' : `${account.access.model_count} models`}
                    </CardDescription>
                </CardHeader>
            </Card>

            <div className="grid gap-6 lg:grid-cols-2">
                <ApiKeyCard token={account.token} />
                <PasswordCard hasPassword={account.has_password} username={account.username} />
            </div>

            <Card>
                <CardHeader>
                    <CardTitle className="flex items-center justify-between">
                        Usage
                        <span className="flex gap-1">
                            {[7, 30, 90].map((value) => (
                                <Button key={value} size="sm" variant={days === value ? 'default' : 'outline'} onClick={() => setDays(value)}>
                                    {value}d
                                </Button>
                            ))}
                        </span>
                    </CardTitle>
                    {usage.data && (
                        <CardDescription>
                            {count(usage.data.totals.requests)} requests · {count(usage.data.totals.total_tokens)} tokens ·{' '}
                            {usd(usage.data.totals.cost_usd)}
                        </CardDescription>
                    )}
                </CardHeader>
                <CardContent>
                    {usage.isLoading ? <Skeleton className="h-24 w-full" /> : (
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    <TableHead>Model</TableHead>
                                    <TableHead className="text-right">Requests</TableHead>
                                    <TableHead className="text-right">Tokens</TableHead>
                                    <TableHead className="text-right">Cost</TableHead>
                                </TableRow>
                            </TableHeader>
                            <TableBody>
                                {(usage.data?.by_model || []).map((row) => (
                                    <TableRow key={row.model}>
                                        <TableCell className="font-mono text-xs">{row.model}</TableCell>
                                        <TableCell className="text-right">{count(row.requests)}</TableCell>
                                        <TableCell className="text-right">{count(row.total_tokens)}</TableCell>
                                        <TableCell className="text-right">{usd(row.cost_usd)}</TableCell>
                                    </TableRow>
                                ))}
                                {!usage.data?.by_model.length && (
                                    <TableRow><TableCell colSpan={4} className="text-center text-muted-foreground">No requests in this period</TableCell></TableRow>
                                )}
                            </TableBody>
                        </Table>
                    )}
                </CardContent>
            </Card>

            <Card>
                <CardHeader><CardTitle>Models you can call</CardTitle></CardHeader>
                <CardContent className="flex flex-wrap gap-2">
                    {models.data?.has_all_models && <Badge>All models</Badge>}
                    {(models.data?.models || []).map((name) => <Badge key={name} variant="secondary" className="font-mono">{name}</Badge>)}
                    {models.data && !models.data.has_all_models && !models.data.models.length && (
                        <span className="text-sm text-muted-foreground">No model has been assigned to this account yet.</span>
                    )}
                </CardContent>
            </Card>
        </div>
    );
}
