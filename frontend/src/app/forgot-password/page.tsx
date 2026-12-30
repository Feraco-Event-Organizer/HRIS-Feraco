import { Metadata } from 'next';
import { ForgotPasswordForm } from '@/components/auth/forgot-password-form';

export const metadata: Metadata = {
  title: 'Lupa password',
  description: 'Minta link untuk membuat password baru akun HRIS.'
};

export default function ForgotPasswordPage() {
  return (
    <main className='bg-background flex min-h-screen flex-col items-center justify-center p-4'>
      <ForgotPasswordForm />
    </main>
  );
}
