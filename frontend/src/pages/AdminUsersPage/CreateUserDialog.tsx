import { useState } from "react";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { PasswordRequirements } from "@/components/shared/PasswordRequirements";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { UserRole } from "./types";
import { roleOptionsFor } from "./roleOptions";

interface CreateUserDialogProps {
  open: boolean;
  /** Resolves true only when the creation mutation succeeded (#1224). */
  onCreate: (username: string, fullName: string, password: string, role: UserRole) => Promise<boolean>;
  onOpenChange: (open: boolean) => void;
  isSuperAdmin: boolean;
}

export function CreateUserDialog({
  open,
  onCreate,
  onOpenChange,
  isSuperAdmin,
}: CreateUserDialogProps) {
  const [username, setUsername] = useState("");
  const [fullName, setFullName] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [role, setRole] = useState<UserRole>("member");
  const [isCreating, setIsCreating] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!username.trim() || username.length < 3) {
      toast.error("Username must be at least 3 characters");
      return;
    }
    if (password.length < 8) {
      toast.error("Password must be at least 8 characters");
      return;
    }
    if (!/[A-Z]/.test(password)) {
      toast.error("Password must contain at least 1 uppercase letter");
      return;
    }
    if (!/\d/.test(password)) {
      toast.error("Password must contain at least 1 digit");
      return;
    }
    if (!password.trim()) {
      toast.error("Password cannot be only whitespace");
      return;
    }
    if (password !== confirmPassword) {
      toast.error("Passwords do not match");
      return;
    }
    setIsCreating(true);
    try {
      const created = await onCreate(username.trim(), fullName.trim(), password, role);
      if (created) {
        setUsername("");
        setFullName("");
        setPassword("");
        setConfirmPassword("");
        setRole("member");
      } else {
        // #1224 AC1: a failed create keeps the typed username, full name and
        // role so the admin can retry after the error toast; the password
        // fields are cleared so plaintext does not linger in the form.
        setPassword("");
        setConfirmPassword("");
      }
    } finally {
      setIsCreating(false);
    }
  };

  const handleOpenChange = (open: boolean) => {
    if (!open) {
      setUsername("");
      setFullName("");
      setPassword("");
      setConfirmPassword("");
      setRole("member");
    }
    onOpenChange(open);
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        className="sm:max-w-[425px]"
        aria-labelledby="create-title"
        aria-describedby="create-desc"
      >
        <DialogHeader>
          <DialogTitle id="create-title">Create New User</DialogTitle>
          <DialogDescription id="create-desc">
            Add a new user to the system.
          </DialogDescription>
        </DialogHeader>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            handleSubmit(e);
          }}
        >
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label htmlFor="create-username">
                Username
                <span className="text-destructive">*</span>
              </Label>
              <Input
                id="create-username"
                placeholder="Enter username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                disabled={isCreating}
                required
                minLength={3}
                aria-describedby="username-hint"
              />
              <p id="username-hint" className="text-xs text-muted-foreground">
                Minimum 3 characters
              </p>
            </div>
            <div className="space-y-2">
              <Label htmlFor="create-fullname">Full Name</Label>
              <Input
                id="create-fullname"
                placeholder="Full name (optional)"
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                disabled={isCreating}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="create-password">
                Password
                <span className="text-destructive">*</span>
              </Label>
              <Input
                id="create-password"
                type="password"
                placeholder="Enter password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={isCreating}
                required
                minLength={8}
                aria-describedby="password-requirements first-signin-note"
              />
              <PasswordRequirements id="password-requirements" />
              <p id="first-signin-note" className="text-sm text-muted-foreground">
                The user must change this password at their first sign-in.
              </p>
            </div>
            <div className="space-y-2">
              <Label htmlFor="create-confirm-password">
                Confirm Password
                <span className="text-destructive">*</span>
              </Label>
              <Input
                id="create-confirm-password"
                type="password"
                placeholder="Re-enter password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                disabled={isCreating}
                required
                aria-describedby="first-signin-note"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="create-role">Role</Label>
              <Select
                value={role}
                onValueChange={(value) => setRole(value as UserRole)}
                disabled={isCreating}
              >
                <SelectTrigger id="create-role">
                  <SelectValue placeholder="Select a role" />
                </SelectTrigger>
                <SelectContent>
                  {roleOptionsFor(isSuperAdmin ? "superadmin" : "admin", {
                    mode: "create",
                  }).map((r) => (
                    <SelectItem key={r.value} value={r.value}>
                      {r.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <DialogFooter className="flex-col gap-2 sm:flex-row">
            <Button
              type="button"
              variant="outline"
              onClick={() => handleOpenChange(false)}
              disabled={isCreating}
              className="w-full sm:w-auto"
            >
              Cancel
            </Button>
            <Button type="submit" disabled={isCreating} className="w-full sm:w-auto">
              {isCreating ? (
                <>
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden="true" />
                  Creating...
                </>
              ) : (
                "Create User"
              )}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
