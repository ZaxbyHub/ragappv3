import * as React from "react"

import { cn } from "@/lib/utils"

interface RadioGroupContextValue {
  value?: string
  onValueChange?: (value: string) => void
  name?: string
  disabled?: boolean
}

const RadioGroupContext = React.createContext<RadioGroupContextValue | undefined>(
  undefined
)

const useRadioGroup = () => {
  const context = React.useContext(RadioGroupContext)
  if (!context) {
    throw new Error("RadioGroupItem must be used within a RadioGroup")
  }
  return context
}

export interface RadioGroupProps
  extends React.HTMLAttributes<HTMLDivElement> {
  value?: string
  defaultValue?: string
  onValueChange?: (value: string) => void
  name?: string
  disabled?: boolean
  orientation?: "horizontal" | "vertical"
}

const RadioGroup = React.forwardRef<HTMLDivElement, RadioGroupProps>(
  (
    {
      className,
      value,
      defaultValue,
      onValueChange,
      name,
      disabled = false,
      orientation = "horizontal",
      children,
      ...props
    },
    ref
  ) => {
    // Generate a stable name using useId if not provided
    const generatedId = React.useId()
    const finalName = name || generatedId

    // Handle controlled vs uncontrolled
    const [internalValue, setInternalValue] = React.useState(defaultValue || "")
    const isControlled = value !== undefined
    const currentValue = isControlled ? value : internalValue

    const handleValueChange = React.useCallback(
      (newValue: string) => {
        if (!isControlled) {
          setInternalValue(newValue)
        }
        onValueChange?.(newValue)
      },
      [isControlled, onValueChange]
    )

    const contextValue: RadioGroupContextValue = {
      value: currentValue,
      onValueChange: handleValueChange,
      name: finalName,
      disabled,
    }

    return (
      <RadioGroupContext.Provider value={contextValue}>
        <div
          ref={ref}
          role="radiogroup"
          className={cn(
            "flex",
            orientation === "vertical" ? "flex-col" : "flex-row",
            className
          )}
          {...props}
        >
          {children}
        </div>
      </RadioGroupContext.Provider>
    )
  }
)
RadioGroup.displayName = "RadioGroup"

export interface RadioGroupItemProps
  extends Omit<React.InputHTMLAttributes<HTMLInputElement>, "type"> {
  value: string
  id?: string
  disabled?: boolean
}

const RadioGroupItem = React.forwardRef<
  HTMLInputElement,
  RadioGroupItemProps
>(({ className, value, id, disabled: itemDisabled, ...props }, ref) => {
  const context = useRadioGroup()
  const finalId = id || `radio-${context.name}-${value}`
  const isDisabled = itemDisabled !== undefined ? itemDisabled : context.disabled
  const checked = context.value === value

  return (
    <label
      htmlFor={finalId}
      className={cn("flex items-center", isDisabled ? "cursor-not-allowed" : "cursor-pointer")}
    >
      <input
        ref={ref}
        type="radio"
        id={finalId}
        name={context.name}
        value={value}
        checked={checked}
        onChange={() => {
          // A disabled option never changes the value, whatever dispatched
          // the event (review F3).
          if (!isDisabled) context.onValueChange?.(value)
        }}
        disabled={isDisabled}
        className={cn(
          "sr-only peer",
          className
        )}
        {...props}
      />
      {/* Visual indicator (review F2): driven by React state via data-state,
          not by a peer-checked variant on the dot, which could never match
          because the dot is not a sibling of the sr-only input. The checked
          item renders a filled dot; peer-* variants stay on this element,
          which IS the input's sibling. It stays a <div>: the e2e focus-outline
          gate measures `input[type="radio"] ~ div`. */}
      <div
        aria-hidden="true"
        data-slot="radio-indicator"
        data-state={checked ? "checked" : "unchecked"}
        className={cn(
          "flex size-4 shrink-0 items-center justify-center rounded-full border-2 border-primary ring-offset-background transition-all",
          "peer-focus-visible:outline-hidden peer-focus-visible:ring-2 peer-focus-visible:ring-ring peer-focus-visible:ring-offset-2",
          "peer-disabled:opacity-50 peer-disabled:cursor-not-allowed"
        )}
      >
        {checked && (
          <span data-slot="radio-dot" className="size-2 rounded-full bg-primary" />
        )}
      </div>
    </label>
  )
})
RadioGroupItem.displayName = "RadioGroupItem"

export { RadioGroup, RadioGroupItem }
