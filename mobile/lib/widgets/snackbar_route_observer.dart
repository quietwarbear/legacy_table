import 'package:flutter/material.dart';

/// Clears visible and queued snackbars whenever the navigator changes routes,
/// so a stale toast (e.g. a login error) never follows the user onto an
/// unrelated screen. Snackbars live on the app-level ScaffoldMessenger, which
/// outlives individual routes, so without this they survive navigation.
class SnackBarClearingObserver extends NavigatorObserver {
  void _clearSnackBars() {
    final context = navigator?.context;
    if (context == null) return;
    ScaffoldMessenger.maybeOf(context)?.clearSnackBars();
  }

  @override
  void didPush(Route<dynamic> route, Route<dynamic>? previousRoute) {
    _clearSnackBars();
  }

  @override
  void didPop(Route<dynamic> route, Route<dynamic>? previousRoute) {
    _clearSnackBars();
  }

  @override
  void didReplace({Route<dynamic>? newRoute, Route<dynamic>? oldRoute}) {
    _clearSnackBars();
  }

  @override
  void didRemove(Route<dynamic> route, Route<dynamic>? previousRoute) {
    _clearSnackBars();
  }
}
