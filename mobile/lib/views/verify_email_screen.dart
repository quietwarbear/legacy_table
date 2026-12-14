import 'package:flutter/material.dart';
import '../services/session_manager.dart';

/// Shows [child] once the signed-in user's email is confirmed. Password
/// signups that haven't clicked their verification link see
/// [VerifyEmailScreen] instead; older and Google/Apple/Facebook accounts
/// pass straight through.
class VerifiedGate extends StatelessWidget {
  final Widget child;
  const VerifiedGate({super.key, required this.child});

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: sessionManager,
      builder: (context, _) {
        final user = sessionManager.currentUser;
        if (user != null && user.needsEmailVerification) {
          return const VerifyEmailScreen();
        }
        return child;
      },
    );
  }
}

class VerifyEmailScreen extends StatefulWidget {
  const VerifyEmailScreen({super.key});

  @override
  State<VerifyEmailScreen> createState() => _VerifyEmailScreenState();
}

class _VerifyEmailScreenState extends State<VerifyEmailScreen> with WidgetsBindingObserver {
  bool _checking = false;
  bool _sending = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  // Coming back from the mail app is the usual moment they've just verified.
  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      sessionManager.refreshUser();
    }
  }

  void _show(String message) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));
  }

  Future<void> _check() async {
    setState(() => _checking = true);
    await sessionManager.refreshUser();
    if (!mounted) return;
    setState(() => _checking = false);
    if (sessionManager.currentUser?.needsEmailVerification ?? false) {
      _show('Not verified yet. Open the link in the email we sent, then try again.');
    }
  }

  Future<void> _resend() async {
    setState(() => _sending = true);
    try {
      await sessionManager.resendEmailVerification();
      _show('We sent a new link. Check your inbox and spam folder.');
    } catch (_) {
      _show("Couldn't send the link. Please try again in a minute.");
    }
    if (mounted) setState(() => _sending = false);
  }

  Future<void> _signOut() async {
    await sessionManager.logout();
    if (!mounted) return;
    Navigator.of(context).pushNamedAndRemoveUntil('/login', (route) => false);
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final address = sessionManager.currentUser?.email ?? 'your email';
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: SingleChildScrollView(
            padding: const EdgeInsets.all(28),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Icon(Icons.mark_email_unread_outlined, size: 56, color: theme.colorScheme.primary),
                const SizedBox(height: 20),
                Text('Check your email',
                    textAlign: TextAlign.center, style: theme.textTheme.headlineMedium),
                const SizedBox(height: 12),
                Text('We sent a link to $address. Open it and tap "Verify my email" to set your table. '
                    'The link works for 48 hours.',
                    textAlign: TextAlign.center, style: theme.textTheme.bodyLarge),
                const SizedBox(height: 28),
                FilledButton(
                  onPressed: _checking ? null : _check,
                  child: Padding(
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    child: Text(_checking ? 'Checking…' : "I've verified my email"),
                  ),
                ),
                const SizedBox(height: 12),
                OutlinedButton(
                  onPressed: _sending ? null : _resend,
                  child: Padding(
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    child: Text(_sending ? 'Sending…' : 'Send a new link'),
                  ),
                ),
                const SizedBox(height: 8),
                TextButton(onPressed: _signOut, child: const Text('Use a different account')),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
