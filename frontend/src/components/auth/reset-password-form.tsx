'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { confirmPasswordReset, validatePasswordResetLink } from '@/lib/auth/auth-client';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Skeleton } from '@/components/ui/skeleton';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Icons } from '@/components/icons';

const MIN_LENGTH = 8; // same as the backend MinimumLengthValidator

type LinkState = 'checking' | 'valid' | 'invalid';

export function ResetPasswordForm() {
  const searchParams = useSearchParams();
  const uid = searchParams.get('uid') ?? '';
  const token = searchParams.get('token') ?? '';

  const [linkState, setLinkState] = useState<LinkState>('checking');
  const [linkError, setLinkError] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [doneMessage, setDoneMessage] = useState('');

  useEffect(() => {
    if (!uid || !token) {
      setLinkError('Link reset password tidak lengkap. Buka link dari email, atau minta link baru.');
      setLinkState('invalid');
      return;
    }
    validatePasswordResetLink(uid, token)
      .then(() => setLinkState('valid'))
      .catch((err: Error) => {
        setLinkError(err.message);
        setLinkState('invalid');
      });
  }, [uid, token]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError('');
    if (password.length < MIN_LENGTH) {
      setError(`Password minimal ${MIN_LENGTH} karakter.`);
      return;
    }
    if (password !== confirm) {
      setError('Konfirmasi password tidak sama.');
      return;
    }
    setSubmitting(true);
    try {
      setDoneMessage(await confirmPasswordReset(uid, token, password));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Gagal menyimpan password. Coba lagi.');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className='w-full max-w-sm space-y-4'>
      <div className='space-y-2 text-center'>
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src='/logo.webp' alt='Logo HRIS' width={64} height={64} className='mx-auto h-16 w-16 object-contain' />
        <h1 className='text-2xl font-semibold tracking-tight'>Buat password baru</h1>
        <p className='text-muted-foreground text-sm'>Setelah disimpan, semua sesi login lain akan dikeluarkan.</p>
      </div>

      {linkState === 'checking' && (
        <div className='space-y-3' aria-busy='true' aria-label='Memeriksa link'>
          <Skeleton className='h-9 w-full' />
          <Skeleton className='h-9 w-full' />
          <Skeleton className='h-9 w-full' />
        </div>
      )}

      {linkState === 'invalid' && (
        <>
          <Alert variant='destructive'>
            <Icons.alertCircle className='h-4 w-4' />
            <AlertDescription>{linkError}</AlertDescription>
          </Alert>
          <Button className='w-full' render={<Link href='/forgot-password' />}>
            Minta link baru
          </Button>
        </>
      )}

      {linkState === 'valid' && doneMessage && (
        <>
          <Alert>
            <Icons.circleCheck className='h-4 w-4' />
            <AlertDescription>{doneMessage}</AlertDescription>
          </Alert>
          <Button className='w-full' render={<Link href='/login' />}>
            Masuk dengan password baru
          </Button>
        </>
      )}

      {linkState === 'valid' && !doneMessage && (
        <form onSubmit={handleSubmit} className='space-y-4'>
          {error && (
            <Alert variant='destructive'>
              <Icons.alertCircle className='h-4 w-4' />
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
          <div className='space-y-2'>
            <Label htmlFor='new-password'>Password baru</Label>
            <div className='relative'>
              <Input
                id='new-password'
                name='new-password'
                type={showPassword ? 'text' : 'password'}
                autoComplete='new-password'
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={submitting}
                minLength={MIN_LENGTH}
                required
              />
              <button
                type='button'
                onClick={() => setShowPassword((prev) => !prev)}
                className='text-muted-foreground hover:text-foreground absolute inset-y-0 right-2 flex cursor-pointer items-center px-2'
                aria-label={showPassword ? 'Sembunyikan password' : 'Tampilkan password'}
              >
                {showPassword ? (
                  <Icons.eyeOff className='h-4 w-4' aria-hidden='true' />
                ) : (
                  <Icons.eye className='h-4 w-4' aria-hidden='true' />
                )}
              </button>
            </div>
            <p className='text-muted-foreground text-xs'>Minimal {MIN_LENGTH} karakter, jangan yang mudah ditebak.</p>
          </div>
          <div className='space-y-2'>
            <Label htmlFor='confirm-password'>Ulangi password baru</Label>
            <Input
              id='confirm-password'
              name='confirm-password'
              type={showPassword ? 'text' : 'password'}
              autoComplete='new-password'
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
              disabled={submitting}
              required
            />
          </div>
          <Button type='submit' className='w-full' disabled={submitting}>
            {submitting && <Icons.spinner className='mr-2 h-4 w-4 animate-spin' />}
            Simpan password baru
          </Button>
        </form>
      )}

      <p className='text-center text-sm'>
        <Link href='/login' className='text-muted-foreground hover:text-foreground underline underline-offset-4'>
          Kembali ke halaman login
        </Link>
      </p>
    </div>
  );
}
