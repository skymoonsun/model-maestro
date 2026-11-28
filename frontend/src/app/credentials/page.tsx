'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Pencil, Plus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import { apiErrorMessage, credentialsApi, type AIServiceInfo, type Credential } from '@/lib/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Switch } from '@/components/ui/switch';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';

const slugOf = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);

function CredentialDialog({ credential, services, onClose }: {
    credential: Credential | null; services: AIServiceInfo[]; onClose: () => void;
}) {
    const queryClient = useQueryClient();
    const [name, setName] = useState(credential?.name || '');
    const [description, setDescription] = useState(credential?.description || '');
    const [serviceKey, setServiceKey] = useState(credential?.service_key || services[0]?.key || '');
    const [secret, setSecret] = useState<Record<string, string>>({});
    const service = services.find((entry) => entry.key === serviceKey);

    const save = useMutation({
        mutationFn: () => {
            // Only the fields that were typed are sent: an empty field keeps what is stored.
            const typed = Object.fromEntries(Object.entries(secret).filter(([, value]) => value));
            return credential
                ? credentialsApi.update(credential.id, { name, description, ...(Object.keys(typed).length ? { secret: typed } : {}) })
                : credentialsApi.create({ name, slug: slugOf(name), description, service_key: serviceKey, secret: typed });
        },
        onSuccess: (saved) => {
            queryClient.invalidateQueries({ queryKey: ['credentials'] });
            const unhealthy = (saved.node_health || []).filter((node) => node.health_status !== 'healthy');
            if (unhealthy.length) toast.warning(`Saved, but ${unhealthy.length} node(s) using it are not healthy`);
            else toast.success('Credential saved');
            onClose();
        },
        onError: (error) => toast.error(apiErrorMessage(error)),
    });

    return (
        <DialogContent>
            <DialogHeader><DialogTitle>{credential ? `Edit ${credential.name}` : 'New credential'}</DialogTitle></DialogHeader>
            <div className="space-y-3 py-2">
                <div>
                    <label className="text-sm text-muted-foreground">Name</label>
                    <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="OpenAI production" />
                </div>
                <div>
                    <label className="text-sm text-muted-foreground">Description</label>
                    <Input value={description} onChange={(e) => setDescription(e.target.value)} />
                </div>
                <div>
                    <label className="text-sm text-muted-foreground">Service</label>
                    <select
                        className="w-full h-9 rounded-md border border-input bg-background px-3 text-sm"
                        value={serviceKey} disabled={!!credential} onChange={(e) => { setServiceKey(e.target.value); setSecret({}); }}
                    >
                        {services.map((entry) => <option key={entry.key} value={entry.key}>{entry.label}</option>)}
                    </select>
                </div>
                {(service?.credential_fields || []).map((field) => (
                    <div key={field.name}>
                        <label className="text-sm text-muted-foreground">
                            {field.label}{field.required ? ' *' : ''}
                            {credential?.has_secret_fields[field.name] && <span className="ml-2 text-xs">(stored — leave empty to keep)</span>}
                        </label>
                        <Input
                            type={field.type === 'text' ? 'text' : 'password'} autoComplete="off"
                            value={secret[field.name] || ''} onChange={(e) => setSecret({ ...secret, [field.name]: e.target.value })}
                        />
                    </div>
                ))}
                <p className="text-xs text-muted-foreground">Secrets are stored encrypted and are never shown again.</p>
            </div>
            <DialogFooter>
                <Button variant="outline" onClick={onClose}>Cancel</Button>
                <Button onClick={() => save.mutate()} disabled={save.isPending || !name.trim()}>Save</Button>
            </DialogFooter>
        </DialogContent>
    );
}

export default function CredentialsPage() {
    const queryClient = useQueryClient();
    const [editing, setEditing] = useState<Credential | null | undefined>(undefined);
    const credentials = useQuery({ queryKey: ['credentials'], queryFn: credentialsApi.list });
    const services = useQuery({ queryKey: ['credential-services'], queryFn: credentialsApi.services });
    const refresh = () => queryClient.invalidateQueries({ queryKey: ['credentials'] });

    const toggle = useMutation({
        mutationFn: (credential: Credential) => credentialsApi.update(credential.id, { is_active: !credential.is_active }),
        onSuccess: refresh,
        onError: (error) => toast.error(apiErrorMessage(error)),
    });
    const remove = useMutation({
        mutationFn: (credential: Credential) => credentialsApi.delete(credential.id),
        onSuccess: () => { refresh(); toast.success('Credential deleted'); },
        onError: (error) => toast.error(apiErrorMessage(error)),
    });
    const label = (key: string) => services.data?.find((entry) => entry.key === key)?.label || key;

    return (
        <Card>
            <CardHeader>
                <CardTitle className="flex items-center justify-between">
                    Credentials
                    <Button size="sm" onClick={() => setEditing(null)} disabled={!services.data}>
                        <Plus className="h-4 w-4 mr-2" /> New credential
                    </Button>
                </CardTitle>
                <CardDescription>
                    A provider secret stored once and used by any number of nodes. Attach one to a node on the node&apos;s page.
                </CardDescription>
            </CardHeader>
            <CardContent>
                {credentials.isLoading ? <Skeleton className="h-32 w-full" /> : (
                    <Table>
                        <TableHeader>
                            <TableRow>
                                <TableHead>Name</TableHead><TableHead>Service</TableHead><TableHead>Stored fields</TableHead>
                                <TableHead>Nodes</TableHead><TableHead>Active</TableHead><TableHead />
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {(credentials.data || []).map((credential) => (
                                <TableRow key={credential.id}>
                                    <TableCell>
                                        <div className="font-medium">{credential.name}</div>
                                        <div className="text-xs text-muted-foreground font-mono">{credential.slug}</div>
                                    </TableCell>
                                    <TableCell>{label(credential.service_key)}</TableCell>
                                    <TableCell className="space-x-1">
                                        {!credential.readable && <Badge variant="destructive">unreadable — enter it again</Badge>}
                                        {Object.entries(credential.has_secret_fields).filter(([, stored]) => stored).map(([field]) => (
                                            <Badge key={field} variant="secondary">{field}</Badge>
                                        ))}
                                    </TableCell>
                                    <TableCell>{credential.node_count}</TableCell>
                                    <TableCell>
                                        <Switch checked={credential.is_active} onCheckedChange={() => toggle.mutate(credential)} />
                                    </TableCell>
                                    <TableCell className="text-right space-x-1">
                                        <Button variant="ghost" size="icon" onClick={() => setEditing(credential)} aria-label="Edit">
                                            <Pencil className="h-4 w-4" />
                                        </Button>
                                        <Button
                                            variant="ghost" size="icon" aria-label="Delete" disabled={credential.node_count > 0}
                                            title={credential.node_count > 0 ? 'In use by a node' : 'Delete'}
                                            onClick={() => { if (window.confirm(`Delete credential "${credential.name}"?`)) remove.mutate(credential); }}
                                        >
                                            <Trash2 className="h-4 w-4" />
                                        </Button>
                                    </TableCell>
                                </TableRow>
                            ))}
                            {!credentials.data?.length && (
                                <TableRow><TableCell colSpan={6} className="text-center text-muted-foreground">No credentials yet</TableCell></TableRow>
                            )}
                        </TableBody>
                    </Table>
                )}
            </CardContent>
            <Dialog open={editing !== undefined} onOpenChange={(open) => { if (!open) setEditing(undefined); }}>
                {editing !== undefined && services.data && (
                    <CredentialDialog credential={editing} services={services.data} onClose={() => setEditing(undefined)} />
                )}
            </Dialog>
        </Card>
    );
}
